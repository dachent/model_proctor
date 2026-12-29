#!/usr/bin/env python3
"""S6 P01: one terminal transition per call, no second write, one owner channel.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
CORE = REPO / "core"
PKG = REPO / "packages" / "arguspilot"
for _path in (str(CORE), str(CORE / "tests"), str(PKG)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import contract_suite  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import selftest_gate  # noqa: E402
import state_schema as schema  # noqa: E402
import transition_wrapper  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
RECORD = "ab" * 32
LANE = "s6/p01"
REPO_ID = "example/repo"
OWNER = "owner-account-1"

_TEMPLATE = []


def template_root():
    if not _TEMPLATE:
        root = Path(tempfile.mkdtemp(prefix="bvh-s6-p01-template-"))
        conn = schema.open_control(root / "control.db", create=True)
        schema.set_incidents_source(conn, "control.db")
        conn.commit()
        conn.close()
        _TEMPLATE.append(root)
    return _TEMPLATE[0]


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += float(seconds)


class Recorder:
    """One ticket, its comments and the objects its writes created."""

    def __init__(self, *, key="PROJ-7", state="INTEGRATE", comments=(),
                 keep_state=None):
        self.key = key
        self.ticket = ifc.TicketView(key, state, 3, title="a ticket",
                                     body="the body")
        self.comments = list(comments)
        self.objects = {}
        self.writes = []
        self.fail_write = None
        self.fail_lookup = False
        self.keep_state = keep_state

    def read_ticket(self, key):
        if key != self.key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN, key)
        return self.ticket

    def read_comments(self, key):
        return [one for one in self.comments if one.key in (None, key)]

    def list_ready(self, query):
        return [self.ticket]

    def transition(self, key, state, source_id, intent_key):
        self.writes.append((key, state, source_id, intent_key))
        note = jira_adapter.transition_note(key, state, source_id)
        body = remote_writes.body_with_key(note, intent_key)
        remote_id = "T-%d" % len(self.writes)
        self.objects[intent_key] = {"body": body, "remote_id": remote_id}
        if self.keep_state is None:
            self.ticket = replace(self.ticket, state=state,
                                  revision=self.ticket.revision + 1)
        if self.fail_write == "after":
            self.fail_write = None
            raise RuntimeError("the connection dropped after the write")
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=state)

    def lookup_by_key(self, intent_key):
        if self.fail_lookup:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ADAPTER_UNKNOWN, "unreachable")
        found = self.objects.get(intent_key)
        if found is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return ifc.Found(key=intent_key, remote_id=found["remote_id"],
                         kind="transition",
                         body_hash=remote_writes.body_hash(found["body"]))

    def validate_delivery(self, key, expected):
        return expected


def comment(comment_id, author=OWNER, key="PROJ-7", body=None):
    return ifc.Comment(comment_id=comment_id, author_id=author,
                       at="2026-12-20T09:00:00",
                       body=(body if body is not None
                             else "DONE PROJ-7 %s" % RECORD), key=key)


class Project:
    def __init__(self, root, tracker, *, fresh=True):
        self.root = Path(root)
        self.db = self.root / "control.db"
        self.root.mkdir(parents=True, exist_ok=True)
        origin = template_root()
        for name in ("control.db", "control.db-wal", "control.db-shm"):
            if (origin / name).exists():
                if fresh or not (self.root / name).exists():
                    shutil.copyfile(str(origin / name), str(self.root / name))
        self.clock = Clock()
        self.conn = schema.open_control(self.db, create=False)
        self.ledger = ledger_module.Ledger(conn=self.conn)
        self.register = grant_register.AuthorityRegister(self.ledger)
        self.tracker = tracker
        self.gate = outbound_gate.OutboundGate(conn=self.conn, lane=LANE,
                                               policy=POLICY)
        self.adapter = self.gate.gated_tracker(tracker)
        self.leases = leases_module.LeaseStore(
            self.db, clock=lambda: remote_writes._iso(self.clock.now))
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=LANE, policy=POLICY, repo=REPO_ID,
            settle_seconds=120, clock=self.clock, sleep=self.clock.sleep,
            lease_store=self.leases)
        self.wrapper = transition_wrapper.TransitionWrapper(
            self.writer, self.adapter, owner_account=OWNER,
            register=self.register)

    def close(self):
        for handle in (self.writer, self.leases, self.conn):
            try:
                handle.close()
            except Exception:
                pass


class Base(unittest.TestCase):
    tracker_kwargs = {}

    def setUp(self):
        remote_writes._CALLS.clear()
        remote_writes._LEFTOVERS.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s6-p01-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tracker = Recorder(**self.tracker_kwargs)
        self.project = Project(self.tmp, self.tracker)
        self.addCleanup(self.project.close)

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(transition_wrapper.WrapperRefused) as ctx:
            call(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        return ctx.exception


class Owner(Base):
    """AUT-2: only a tracker comment of the owner is an approval."""

    tracker_kwargs = {"comments": (comment("1001"), comment("1002", author="a bot"),
                                   comment("1003", key="PROJ-8"))}

    def test_a_transcript_line_creates_no_approval(self):
        self.refused(ifc.TRANSCRIPT_NOT_APPROVAL,
                     self.project.wrapper.transition, key="PROJ-7",
                     state="DONE", source_id="transcript:line-42",
                     intent_key="bvh:t-1")
        self.assertEqual(self.tracker.writes, [])

    def test_a_prompt_is_not_an_approval(self):
        self.refused(ifc.TRANSCRIPT_NOT_APPROVAL,
                     self.project.wrapper.transition, key="PROJ-7",
                     state="DONE", source_id="prompt:p-9",
                     intent_key="bvh:t-1", record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])

    def test_a_captured_message_is_evidence_and_not_the_approval(self):
        self.refused(ifc.TRANSCRIPT_NOT_APPROVAL,
                     self.project.wrapper.transition, key="PROJ-7",
                     state="DONE", source_id="user_message:m-1",
                     intent_key="bvh:t-1", record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])
        outcome = self.project.wrapper.transition(
            "PROJ-7", "DONE", source_id="jira:comment:1001",
            intent_key="bvh:t-2", record_hash=RECORD,
            evidence={"message_id": "m-1", "attribution": "unattributed"})
        self.assertTrue(outcome.confirmed, outcome.why)
        self.assertEqual(outcome.source_id, "jira:comment:1001")
        self.assertEqual(outcome.author_id, OWNER)
        self.assertEqual(outcome.evidence,
                         {"message_id": "m-1", "attribution": "unattributed"})

    def test_a_capture_alone_authorises_nothing(self):
        self.project.tracker.comments = []
        self.refused(transition_wrapper.SOURCE_NOT_FOUND,
                     self.project.wrapper.transition, key="PROJ-7",
                     state="DONE", source_id="jira:comment:1001",
                     intent_key="bvh:t-6", record_hash=RECORD,
                     evidence={"message_id": "m-1", "attribution": "owner"})
        self.assertEqual(self.tracker.writes, [])

    def test_a_comment_by_another_author_is_not_an_approval(self):
        self.refused(transition_wrapper.SOURCE_NOT_OWNER,
                     self.project.wrapper.transition, key="PROJ-7",
                     state="DONE", source_id="jira:comment:1002",
                     intent_key="bvh:t-1", record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])

    def test_a_source_the_ticket_does_not_carry_is_refused(self):
        self.refused(transition_wrapper.SOURCE_NOT_FOUND,
                     self.project.wrapper.transition, key="PROJ-7",
                     state="DONE", source_id="jira:comment:1003",
                     intent_key="bvh:t-1", record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])

    def test_an_owner_comment_lets_the_transition_through(self):
        outcome = self.project.wrapper.transition(
            "PROJ-7", "DONE", source_id="jira:comment:1001",
            intent_key="bvh:t-3", record_hash=RECORD)
        self.assertTrue(outcome.confirmed, outcome.why)
        self.assertEqual(outcome.observed, "DONE")
        self.assertEqual(len(self.tracker.writes), 1)


class Once(Base):
    """One terminal transition per call; a lost reply is never a second write."""

    tracker_kwargs = {"comments": (comment("1001"),)}

    def transition(self, intent="bvh:s6-p01-1", **kwargs):
        return self.project.wrapper.transition(
            "PROJ-7", "DONE", source_id="jira:comment:1001",
            intent_key=intent, record_hash=RECORD, **kwargs)

    def test_one_call_writes_one_terminal_transition(self):
        outcome = self.transition()
        self.assertTrue(outcome.confirmed, outcome.why)
        self.assertTrue(outcome.sent)
        self.assertEqual(len(self.tracker.writes), 1)
        self.assertEqual(outcome.observed, "DONE")

    def test_the_same_intent_twice_writes_once(self):
        first = self.transition()
        second = self.transition()
        self.assertTrue(first.sent)
        self.assertFalse(second.sent)
        self.assertTrue(second.confirmed, second.why)
        self.assertEqual(len(self.tracker.writes), 1)

    def test_a_lost_reply_is_settled_by_the_lookup_and_not_written_again(self):
        self.tracker.fail_write = "after"
        outcome = self.transition()
        self.assertTrue(outcome.confirmed, outcome.why)
        self.assertEqual(len(self.tracker.writes), 1)
        again = self.transition()
        self.assertFalse(again.sent)
        self.assertEqual(len(self.tracker.writes), 1)

    def test_an_unresolved_reply_is_in_doubt_and_a_later_call_writes_nothing(self):
        self.tracker.fail_write = "after"
        self.tracker.fail_lookup = True
        first = self.transition()
        self.assertEqual(first.state, transition_wrapper.IN_DOUBT, first.why)
        self.assertEqual(len(self.tracker.writes), 1)
        self.tracker.fail_lookup = False
        second = self.transition()
        self.assertTrue(second.confirmed, second.why)
        self.assertFalse(second.sent)
        self.assertEqual(len(self.tracker.writes), 1)

    def test_the_read_back_names_the_state_it_saw(self):
        self.tracker.keep_state = "INTEGRATE"
        outcome = self.transition()
        self.assertEqual(outcome.state, transition_wrapper.NOT_CONFIRMED)
        self.assertEqual(outcome.observed, "INTEGRATE")
        self.assertEqual(outcome.code, transition_wrapper.READ_BACK_MISMATCH)
        self.assertEqual(len(self.tracker.writes), 1)

    def test_a_state_outside_the_ticket_vocabulary_is_refused_before_a_write(self):
        self.refused(ifc.ILLEGAL_TRANSITION, self.project.wrapper.transition,
                     key="PROJ-7", state="SHIPPED", source_id="jira:comment:1001",
                     intent_key="bvh:t-4", record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])

    def test_a_number_for_the_state_is_refused(self):
        self.refused(ifc.ARGUMENT_MISSING, self.project.wrapper.transition,
                     key="PROJ-7", state=5, source_id="jira:comment:1001",
                     intent_key="bvh:t-5")
        self.assertEqual(self.tracker.writes, [])

    def test_an_intent_key_that_is_not_a_bvh_key_is_refused(self):
        self.refused(ifc.INTENT_KEY_REQUIRED, self.project.wrapper.transition,
                     key="PROJ-7", state="DONE",
                     source_id="jira:comment:1001", intent_key="mine-1",
                     record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])

    def test_a_restart_settles_the_same_intent_without_a_second_write(self):
        self.tracker.fail_write = "after"
        self.tracker.fail_lookup = True
        first = self.transition()
        self.assertEqual(first.state, transition_wrapper.IN_DOUBT, first.why)
        self.project.close()
        self.tracker.fail_lookup = False
        restarted = Project(self.tmp, self.tracker, fresh=False)
        self.addCleanup(restarted.close)
        again = restarted.wrapper.transition(
            "PROJ-7", "DONE", source_id="jira:comment:1001",
            intent_key="bvh:s6-p01-1", record_hash=RECORD)
        self.assertTrue(again.confirmed, again.why)
        self.assertFalse(again.sent)
        self.assertEqual(len(self.tracker.writes), 1)

    def test_an_empty_source_is_refused(self):
        self.refused(ifc.ARGUMENT_MISSING, self.project.wrapper.transition,
                     key="PROJ-7", state="DONE", source_id=" ",
                     intent_key="bvh:t-1", record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])


class Adapter(unittest.TestCase):
    """The tracker adapter over the port's live read path."""

    def setUp(self):
        saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()

        def restore():
            if saved is None:
                os.environ.pop(selftest_gate.ENV, None)
            else:
                os.environ[selftest_gate.ENV] = saved
        self.addCleanup(restore)

    def adapter(self, scene):
        return jira_adapter.JiraTrackerAdapter(
            transport=jira_adapter.SceneTransport(scene))

    def test_a_view_that_names_another_ticket_is_not_evidence(self):
        adapter = self.adapter({"key": "PROJ-8", "state": "INTEGRATE"})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.read_ticket("PROJ-7")
        self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_a_transition_posts_its_intent_key_and_is_found_by_it(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "INTEGRATE"})
        delivery = adapter.transition("PROJ-7", "DONE", "jira:comment:1001",
                                      "bvh:adapter-1")
        self.assertEqual(delivery.read_back, "DONE")
        found = adapter.lookup_by_key("bvh:adapter-1")
        self.assertEqual(found.kind, "transition")
        self.assertEqual(adapter.read_ticket("PROJ-7").state, "DONE")
        posted = [row for row in adapter._transport.scene["comments"]
                  if "bvh:adapter-1" in (row.get("body") or "")]
        self.assertEqual(len(posted), 1)
        self.assertTrue(posted[0]["body"].endswith("bvh:adapter-1"))

    def test_a_state_outside_the_ticket_vocabulary_writes_nothing(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "INTEGRATE"})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.transition("PROJ-7", "SHIPPED", "jira:comment:1001",
                               "bvh:adapter-2")
        self.assertEqual(ctx.exception.code, ifc.ILLEGAL_TRANSITION)
        self.assertEqual(adapter._transport.writes, [])

    def test_a_missing_intent_key_is_refused(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "INTEGRATE"})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.transition("PROJ-7", "DONE", "jira:comment:1001", "")
        self.assertEqual(ctx.exception.code, ifc.INTENT_KEY_REQUIRED)
        self.assertEqual(adapter._transport.writes, [])

    def test_a_lookup_of_a_key_nobody_holds_is_missing(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "INTEGRATE"})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.lookup_by_key("bvh:nothing")
        self.assertEqual(ctx.exception.code, ifc.KEY_LOOKUP_MISSING)

    def test_a_comment_listing_names_id_author_and_text(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "INTEGRATE",
                                "comments": [
                                    {"id": "1001", "created": "2026-12-20T09:00:00",
                                     "author": {"accountId": "owner-account-1"},
                                     "body": "go ahead"}]})
        rows = adapter.read_comments("PROJ-7")
        self.assertEqual([(row.comment_id, row.author_id, row.body) for row in rows],
                         [("1001", "owner-account-1", "go ahead")])

    def test_an_injected_transport_is_refused_without_the_token(self):
        saved = os.environ.pop(selftest_gate.ENV, None)
        try:
            with self.assertRaises(RuntimeError) as ctx:
                jira_adapter.JiraTrackerAdapter(
                    transport=jira_adapter.SceneTransport({"key": "PROJ-7"}))
            self.assertIn("not_permitted_in_production", str(ctx.exception))
        finally:
            if saved is not None:
                os.environ[selftest_gate.ENV] = saved

    def test_a_view_with_a_numeric_status_is_unknown(self):
        adapter = self.adapter({"key": "PROJ-7", "state": 5})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.read_ticket("PROJ-7")
        self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_the_state_is_the_tracker_s_own_text(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "In Progress"})
        self.assertEqual(adapter.read_ticket("PROJ-7").state, "In Progress")

    def test_an_inward_blocks_link_names_the_dependency(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "CODING", "links": [
            {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-3"}},
            {"type": {"name": "Relates"}, "inwardIssue": {"key": "PROJ-4"}}]})
        self.assertEqual(adapter.read_ticket("PROJ-7").dependencies, ("PROJ-3",))

    def test_an_outward_blocks_link_names_the_dependency(self):
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=jira_adapter.SceneTransport(
                {"key": "PROJ-7", "state": "CODING", "links": [
                    {"type": {"name": "Blocks"},
                     "outwardIssue": {"key": "PROJ-5"}}]}),
            blocks_link_config={"name": "Blocks", "direction": "outward"})
        self.assertEqual(adapter.read_ticket("PROJ-7").dependencies, ("PROJ-5",))

    def test_a_link_list_that_cannot_be_read_is_not_an_empty_set(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "CODING",
                                "no_links": True})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.read_ticket("PROJ-7")
        self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("PROJ-7", str(ctx.exception))

    def test_a_blocks_link_with_no_issue_on_its_side_is_unreadable(self):
        adapter = self.adapter({"key": "PROJ-7", "state": "CODING", "links": [
            {"type": {"name": "Blocks"}, "outwardIssue": {"key": "PROJ-5"}}]})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            adapter.read_ticket("PROJ-7")
        self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN)

    def test_a_blocks_link_config_without_a_direction_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            jira_adapter.JiraTrackerAdapter(
                transport=jira_adapter.SceneTransport({"key": "PROJ-7",
                                                      "state": "CODING"}),
                blocks_link_config={"name": "Blocks"})
        self.assertEqual(ctx.exception.code, ifc.PREDICATE_EXPRESSION)


class Scene(unittest.TestCase):
    """The shipped check: a scene runs the wrapper and exits on its outcome."""

    def scene(self, **kwargs):
        scene = {"tracker": {"key": "PROJ-7", "state": "INTEGRATE",
                            "comments": [{"id": "1001",
                                          "author": {"accountId": OWNER},
                                          "body": "DONE PROJ-7 " + RECORD}]},
                 "state": "DONE", "source": "jira:comment:1001",
                 "intent": "bvh:scene-1", "record_hash": RECORD}
        scene.update(kwargs)
        return scene

    def test_a_scene_with_the_owner_comment_confirms_one_write(self):
        result = transition_wrapper.run_scene(self.scene())
        self.assertEqual(result["state"], transition_wrapper.CONFIRMED, result)
        self.assertEqual(result["writes"], 1)

    def test_a_scene_with_a_transcript_source_refuses_with_a_code(self):
        import contextlib
        import io
        result = self.scene(source="transcript:line-42")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scene.json"
            path.write_text(json.dumps(result), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = transition_wrapper.main(["--scene", str(path)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["code"],
                         ifc.TRANSCRIPT_NOT_APPROVAL)


class Through(unittest.TestCase):
    """The keyed writes through `core/remote_writes.py`, on a platform stand-in.

    The transport behaves like the platform on the points that matter here: a
    comment and a plan are ordinary comments on the ticket, a transition moves the
    status, the search answers with what was posted, and one reply can be lost
    after the write landed.
    """

    def setUp(self):
        saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(self._restore_env, saved)
        self.scene = {"key": "PROJ-7", "state": "INTEGRATE", "revision": 3,
                      "fields": {}, "links": [],
                      "comments": [{"id": "1001",
                                    "author": {"accountId": OWNER},
                                    "body": "DONE PROJ-7 " + RECORD}]}
        self.transport = jira_adapter.SceneTransport(self.scene)
        self.adapter = jira_adapter.JiraTrackerAdapter(transport=self.transport)
        remote_writes._CALLS.clear()
        remote_writes._LEFTOVERS.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s6-p01-through-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = Project(self.tmp, self.adapter)
        self.addCleanup(self.project.close)

    @staticmethod
    def _restore_env(saved):
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved

    def objects(self, key):
        return [row for row in self.scene["comments"]
                if key in (row.get("body") or "")]

    def send(self, kind, note, call, key):
        return self.project.writer.send(
            self.project.adapter, call, kind=kind, target="PROJ-7", body=note,
            key=key, ticket_key="PROJ-7")

    def test_a_comment_is_confirmed_once_and_found_by_its_key(self):
        note = jira_adapter.comment_note("PROJ-7", "the plan is published")
        out = self.send("comment", note,
                        lambda gated, intent: gated.comment("PROJ-7", note, intent),
                        "bvh:p01-c1")
        self.assertEqual(out.intent.state, "CONFIRMED", out.why)
        found = self.project.adapter.lookup_by_key("bvh:p01-c1")
        self.assertEqual(found.kind, "comment")
        self.assertEqual(len(self.objects("bvh:p01-c1")), 1)

    def test_a_plan_publish_is_confirmed_and_reported_as_a_plan(self):
        plan = ifc.PlanView(locator="jira:PROJ-7/comment", digest="d" * 64,
                            version="3", body="## Implementation Plan\n")
        note = jira_adapter.plan_note("PROJ-7", plan.digest) + "\n" + plan.body
        out = self.send(
            "plan_publish", note,
            lambda gated, intent: gated.publish_plan("PROJ-7", plan, "0", intent),
            "bvh:p01-p1")
        self.assertEqual(out.intent.state, "CONFIRMED", out.why)
        self.assertEqual(self.project.adapter.lookup_by_key("bvh:p01-p1").kind,
                         "plan")
        self.assertEqual(len(self.objects("bvh:p01-p1")), 1)

    def test_a_transition_is_confirmed_and_reported_as_a_transition(self):
        note = jira_adapter.transition_note("PROJ-7", "DONE", "jira:comment:1001")
        out = self.send(
            "status_write", note,
            lambda gated, intent: gated.transition("PROJ-7", "DONE",
                                                   "jira:comment:1001", intent),
            "bvh:p01-t1")
        self.assertEqual(out.intent.state, "CONFIRMED", out.why)
        self.assertEqual(self.project.adapter.lookup_by_key("bvh:p01-t1").kind,
                         "transition")
        self.assertEqual(self.scene["state"], "DONE")
        self.assertEqual(len(self.objects("bvh:p01-t1")), 1)

    def test_a_lost_comment_reply_is_settled_once_and_written_once(self):
        self.scene["fail"] = "comment_after"
        note = jira_adapter.comment_note("PROJ-7", "after a lost reply")
        first = self.send("comment", note,
                          lambda gated, intent: gated.comment("PROJ-7", note, intent),
                          "bvh:p01-c2")
        self.assertEqual(first.intent.state, "CONFIRMED", first.why)
        self.assertEqual(len(self.objects("bvh:p01-c2")), 1)
        second = self.send("comment", note,
                           lambda gated, intent: gated.comment("PROJ-7", note, intent),
                           "bvh:p01-c2")
        self.assertFalse(second.sent)
        self.assertEqual(len(self.objects("bvh:p01-c2")), 1)

    def test_two_objects_with_one_key_are_doubt_and_named(self):
        note = jira_adapter.comment_note("PROJ-7", "twice")
        for remote_id in ("9001", "9002"):
            self.scene["comments"].append(
                {"id": remote_id, "author": {"accountId": OWNER},
                 "body": remote_writes.body_with_key(note, "bvh:p01-c3")})
        with self.assertRaises(ifc.InterfaceRefused) as ctx:
            self.project.adapter.lookup_by_key("bvh:p01-c3")
        self.assertEqual(ctx.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("9001", str(ctx.exception))
        self.assertIn("9002", str(ctx.exception))
        out = self.send("comment", note,
                        lambda gated, intent: gated.comment("PROJ-7", note, intent),
                        "bvh:p01-c3")
        self.assertNotEqual(out.intent.state, "CONFIRMED", out.why)

    def test_a_comment_the_search_has_not_indexed_is_found_on_its_own_ticket(self):
        """r25 (1): the ticket's own comments are read before the lagging search.

        The intent's `target` is the ticket the comment was written on; the
        adapter's `lookup_on` reads it whole, so a comment the search has not
        indexed yet is **found** -- confirmed, and never written twice.
        """
        self.scene["fail"] = "comment_after"
        self.scene["lag_search"] = True
        writer = remote_writes.RemoteWriter(
            self.project.db, lane=LANE, policy=POLICY, repo=REPO_ID,
            settle_seconds=30, clock=self.project.clock,
            sleep=self.project.clock.sleep, lease_store=self.project.leases)
        self.addCleanup(writer.close)
        note = jira_adapter.comment_note("PROJ-7", "not yet indexed")

        def call(gated, intent):
            return gated.comment("PROJ-7", note, intent)

        first = writer.send(self.project.adapter, call, kind="comment",
                            target="PROJ-7", body=note, key="bvh:p01-c4")
        self.assertEqual(first.intent.state, "CONFIRMED", first.why)
        self.project.clock.now += 60
        second = writer.send(self.project.adapter, call, kind="comment",
                             target="PROJ-7", body=note, key="bvh:p01-c4")
        self.assertEqual(second.intent.state, "CONFIRMED", second.why)
        self.assertFalse(second.sent, second.why)
        self.assertEqual(len(self.objects("bvh:p01-c4")), 1)


class Lines(Base):
    """R7: the owner's word is a whole line of the closed form, nothing else."""

    tracker_kwargs = {"comments": (
        comment("1001", body="No. Do not close this ticket."),
        comment("1002", body="> agent: may I close it as DONE?\nNo, not yet."),
        comment("1003", body="DONE PROJ-7 " + RECORD),
        comment("1004", body="DONE PROJ-8 " + RECORD),
        comment("1005", body="DONE proj-7 " + RECORD),
        comment("1006", body="- [x] DONE PROJ-7 " + RECORD))}

    def approve(self, source, record=RECORD):
        want = source.rsplit(":", 1)[-1]
        self.project.tracker.comments = [one for one in self.tracker.comments
                                         if one.comment_id == want]
        return self.project.wrapper.transition(
            "PROJ-7", "DONE", source_id=source,
            intent_key="bvh:l-" + source.rsplit(":", 1)[-1], record_hash=record)

    def test_a_no_is_not_an_act(self):
        self.refused(transition_wrapper.NOT_AN_OWNER_ACT, self.approve,
                     "jira:comment:1001")
        self.assertEqual(self.tracker.writes, [])

    def test_a_quoted_question_and_a_no_are_not_an_act(self):
        self.refused(transition_wrapper.NOT_AN_OWNER_ACT, self.approve,
                     "jira:comment:1002")
        self.assertEqual(self.tracker.writes, [])

    def test_the_done_line_closes_its_own_ticket(self):
        outcome = self.approve("jira:comment:1003")
        self.assertTrue(outcome.confirmed, outcome.why)

    def test_a_done_line_for_another_ticket_is_no_act(self):
        self.refused(transition_wrapper.NOT_AN_OWNER_ACT, self.approve,
                     "jira:comment:1004")
        self.assertEqual(self.tracker.writes, [])

    def test_a_done_line_in_another_case_is_no_act(self):
        self.refused(transition_wrapper.NOT_AN_OWNER_ACT, self.approve,
                     "jira:comment:1005")
        self.assertEqual(self.tracker.writes, [])

    def test_a_list_item_is_not_a_whole_line(self):
        self.refused(transition_wrapper.NOT_AN_OWNER_ACT, self.approve,
                     "jira:comment:1006")
        self.assertEqual(self.tracker.writes, [])

    def test_an_owner_who_spoke_again_after_the_act_is_refused(self):
        self.project.tracker.comments = [
            comment("1003"), comment("1007", body="on second thought, not yet")]
        self.refused(transition_wrapper.OWNER_SPOKE_AGAIN,
                     self.project.wrapper.transition, "PROJ-7", "DONE",
                     source_id="jira:comment:1003", intent_key="bvh:l-1003",
                     record_hash=RECORD)
        self.assertEqual(self.tracker.writes, [])

    def test_another_record_hash_is_not_this_close(self):
        self.refused(transition_wrapper.NOT_AN_OWNER_ACT, self.approve,
                     "jira:comment:1003", record="cd" * 32)
        self.assertEqual(self.tracker.writes, [])


class Contract(unittest.TestCase):
    """B7: S-PLN-A's own contract suite, on this adapter and its scene."""

    def setUp(self):
        saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(self._restore_env, saved)

    @staticmethod
    def _restore_env(saved):
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved

    def factory(self):
        return jira_adapter.JiraTrackerAdapter(
            transport=jira_adapter.SceneTransport(_suite_scene()))

    def test_the_frozen_suite_passes_on_this_adapter(self):
        contract_suite.check_interface(self, "TrackerAdapter",
                                       factory=self.factory,
                                       expect="implemented")


def _suite_scene():
    """The board and the seeds S-PLN-A's suite asks for, in this adapter's scene."""
    def ticket(key, state, revision=1, links=None, fields=None):
        return {"key": key, "state": state, "revision": revision,
                "summary": key, "description": "", "comments": [],
                "fields": dict(fields or {}), "links": list(links or [])}
    blocked = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-3"}}
    cycle_a = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-8"}}
    cycle_b = {"type": {"name": "Blocks"}, "inwardIssue": {"key": "PROJ-7"}}
    tickets = {
        "PROJ-1": dict(ticket("PROJ-1", "CODING"), comments=[
            {"id": "p-1", "author": {"accountId": "agent"},
             "body": "plan: PROJ-1 d1\nbvh:seeded-plan"}]),
        "PROJ-2": ticket("PROJ-2", "CODING"),
        "PROJ-3": ticket("PROJ-3", "DONE"),
        "PROJ-4": ticket("PROJ-4", "DONE"),
        "PROJ-5": ticket("PROJ-5", "DONE"),
        "PROJ-6": ticket("PROJ-6", "CODING"),
        "PROJ-7": ticket("PROJ-7", "CODING", links=[cycle_a]),
        "PROJ-8": ticket("PROJ-8", "CODING", links=[cycle_b]),
        "PROJ-9": ticket("PROJ-9", "CODING", links=[blocked]),
        "PROJ-10": ticket("PROJ-10", "CODING"),
    }
    tickets["PROJ-10"]["no_links"] = True
    return {"tickets": tickets,
            "settings": [{"name": "done_statuses", "state": "present",
                          "value": "DONE"},
                         {"name": "owner_only:DONE", "state": "present",
                          "value": "owner only"}],
            "seed": {"ticket_key": "PROJ-1", "second_ticket_key": "PROJ-2",
                     "planless_key": "PROJ-6", "field_name": "assignment",
                     "unwritable_field": "readonly",
                     "board_keys": ["PROJ-1", "PROJ-3", "PROJ-4", "PROJ-5",
                                    "PROJ-2", "PROJ-6"],
                     "open_keys": ["PROJ-1", "PROJ-2", "PROJ-6"],
                     "cycle_keys": ["PROJ-7", "PROJ-8"],
                     "blocked_pairs": [["PROJ-9", "PROJ-3"]],
                     "unreadable_link_key": "PROJ-10",
                     "raw_states": {"PROJ-1": "CODING", "PROJ-3": "DONE"},
                     "tracker_settings": {"done_statuses": "present",
                                          "owner_only:DONE": "present"}}}


class Shipped(unittest.TestCase):
    """The module as it ships: its CLI, a relative path, no stand-in in the env."""

    def run_cli(self, cwd, *args):
        import subprocess
        env = {key: value for key, value in os.environ.items()
               if key not in (selftest_gate.ENV, "ARGUS_SESSION_ID",
                              "DELEGATE_CONFIG")}
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, str(PKG / "transition_wrapper.py"), *args],
            cwd=str(cwd), env=env, capture_output=True, text=True, timeout=180)

    def scene(self, **kwargs):
        document = {"tracker": {"key": "PROJ-7", "state": "INTEGRATE",
                               "comments": [{"id": "1001",
                                             "author": {"accountId": OWNER},
                                             "body": "DONE PROJ-7 " + RECORD}]},
                    "state": "DONE", "source": "jira:comment:1001",
                    "intent": "bvh:shipped-1", "record_hash": RECORD}
        document.update(kwargs)
        return document

    def test_the_shipped_check_runs_from_a_relative_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "scene.json").write_text(json.dumps(self.scene()),
                                              encoding="utf-8")
            done = self.run_cli(tmp, "--scene", "scene.json")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(answer["state"], transition_wrapper.CONFIRMED, answer)
        self.assertEqual(answer["writes"], 1)

    def test_an_unreadable_scene_is_a_typed_refusal(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scene.json"
            path.write_text("{not json", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = transition_wrapper.main(["--scene", str(path)])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue().strip())["code"],
                         "scene_unreadable")


if __name__ == "__main__":
    unittest.main()
