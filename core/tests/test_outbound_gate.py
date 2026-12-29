#!/usr/bin/env python3
"""P10: the one gate every outbound write passes (STO-6, at GA).

Two checks stand between an adapter and the remote, in this order:

  1. the incident gate — a lane with an open incident writes nothing, and a
     store that is unmigrated or unreadable refuses rather than reads as clear;
  2. the project's `data_policy`, through `outbound_scan.require_allowed` — the
     one engine, the one call, fail-closed when the policy says so.

Only then is the wrapped adapter called. Both carries this closes are about
wiring: `outbound_scan.require_allowed` and `incidents_store` had no production
caller, and every adapter write goes through them here.

Synthetic keys are assembled at run time from split literals, so no
provider-shaped string exists in the tree and the repository's own `gitleaks
dir` stays clean while the engine is still shown blocking a real shape.

Run: python -m unittest discover -s core/tests -v
"""
import dataclasses
import inspect
import json
import os
import shutil
import sys
import sqlite3
import subprocess
import tempfile
import time
import traceback
import typing
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests"))   # sibling doubles, by path or discovery

import adapter_doubles  # noqa: E402
import contract_suite  # noqa: E402
import incidents_migrate  # noqa: E402
import incidents_store as store  # noqa: E402
import interfaces as ifc  # noqa: E402
import outbound_gate as gate_mod  # noqa: E402
import outbound_scan  # noqa: E402
import state_schema  # noqa: E402


def synthetic(kind="aws"):
    """A provider-shaped key assembled from parts, so it is in no file."""
    tail = uuid.uuid4().hex
    if kind == "aws":
        return "".join(["AK", "IA"]) + tail[:16].upper()
    if kind == "openai":
        return "".join(["s", "k", "-", "live", "-"]) + tail + uuid.uuid4().hex[:8]
    raise AssertionError(kind)


FAIL_CLOSED = {"scan": "secret-engine/v1", "fail_closed": True}
PERMISSIVE = {"scan": "secret-engine/v1", "fail_closed": False}


class RecordingScanner:
    """A scanner that records what it was asked, and answers as told.

    `allowed=None` delegates to the real engine with the policy the gate passes,
    so a test can watch the call and still have the engine decide.
    """

    def __init__(self, allowed=None, reason="fixture", explode=False):
        self.allowed = allowed
        self.reason = reason
        self.explode = explode
        self.calls = []

    def scan(self, op, target, body=None, policy=None):
        self.calls.append((op, target, body))
        if self.explode:
            raise RuntimeError("the engine exploded while reading " + str(body))
        if self.allowed is None:
            return outbound_scan.scan(op, target, body=body, policy=policy)
        return outbound_scan.Verdict(self.allowed, self.reason)


class RecordingTracker:
    """A tracker adapter double: the documented answers and refusals, recorded.

    Test code only: P10's gate must pass every call through unchanged, so this
    has to refuse exactly what `core/interfaces.py` documents and nothing else.
    """

    def __init__(self):
        self.calls = []
        self.written = {}

    def _refuse(self, call, code, detail=None):
        raise ifc.InterfaceRefused("TrackerAdapter", call, code, detail)

    def _record(self, call, args):
        self.calls.append((call, args))

    def read_ticket(self, key):
        self._record("read_ticket", (key,))
        if not key:
            self._refuse("read_ticket", ifc.ARGUMENT_MISSING)
        return ifc.TicketView(key=key, state="CODING", revision=0, title="t")

    def list_ready(self, query):
        self._record("list_ready", (query,))
        if not query:
            self._refuse("list_ready", ifc.ADAPTER_UNKNOWN)
        return []

    def comment(self, key, body, intent_key):
        self._record("comment", (key, body, intent_key))
        if not key:
            self._refuse("comment", ifc.ARGUMENT_MISSING)
        if not intent_key:
            self._refuse("comment", ifc.INTENT_KEY_REQUIRED)
        self.written[intent_key] = body
        return ifc.Delivery("written", key=intent_key, remote_id="TC-1",
                            read_back=body)

    def transition(self, key, state, source_id, intent_key):
        self._record("transition", (key, state, source_id, intent_key))
        if not key:
            self._refuse("transition", ifc.ARGUMENT_MISSING)
        if not intent_key:
            self._refuse("transition", ifc.INTENT_KEY_REQUIRED)
        if state not in ifc.TICKET_STATES:
            self._refuse("transition", ifc.ILLEGAL_TRANSITION)
        self.written[intent_key] = state
        return ifc.Delivery("written", key=intent_key, remote_id="TT-1")

    def lookup_by_key(self, intent_key):
        self._record("lookup_by_key", (intent_key,))
        if not intent_key:
            self._refuse("lookup_by_key", ifc.ARGUMENT_MISSING)
        if intent_key not in self.written:
            self._refuse("lookup_by_key", ifc.KEY_LOOKUP_MISSING)
        return ifc.Found(key=intent_key, remote_id="TC-1", kind="comment")

    def read_comments(self, key):
        self._record("read_comments", (key,))
        if not key:
            self._refuse("read_comments", ifc.ARGUMENT_MISSING)
        return []

    def publish_plan(self, key, plan, expected_version, intent_key):
        self._record("publish_plan", (key, plan, expected_version, intent_key))
        if not key:
            self._refuse("publish_plan", ifc.ARGUMENT_MISSING)
        if not intent_key:
            self._refuse("publish_plan", ifc.INTENT_KEY_REQUIRED)
        if expected_version != plan.version:
            self._refuse("publish_plan", ifc.VERSION_CONFLICT)
        self.written[intent_key] = plan.digest
        return ifc.Delivery("written", key=intent_key, remote_id="TP-1")

    def read_plan(self, key):
        self._record("read_plan", (key,))
        if not key:
            self._refuse("read_plan", ifc.ARGUMENT_MISSING)
        return ifc.PlanView(locator="comment:1", digest="d", version="v1")

    def set_field(self, key, field, value, expected_version, intent_key):
        self._record("set_field", (key, field, value, expected_version,
                                   intent_key))
        if not key or not field or not value:
            self._refuse("set_field", ifc.ARGUMENT_MISSING)
        if not intent_key:
            self._refuse("set_field", ifc.INTENT_KEY_REQUIRED)
        self.written[intent_key] = value
        return ifc.Delivery("written", key=intent_key, remote_id="TF-1",
                            read_back=value)

    def read_field(self, key, field):
        self._record("read_field", (key, field))
        if not key or not field:
            self._refuse("read_field", ifc.ARGUMENT_MISSING)
        return ifc.FieldView("", "0")

    def read_settings(self):
        self._record("read_settings", ())
        return [ifc.SettingView("owner_only_done", "present", "owner only")]

    def validate_delivery(self, key, expected):
        self._record("validate_delivery", (key, expected))
        if not key or expected is None:
            self._refuse("validate_delivery", ifc.ARGUMENT_MISSING)
        return expected


class RecordingCodeHost:
    """A code-host double: every method answers, and records that it was called."""

    def __init__(self):
        self.calls = []
        self.heads = {"main": "sha-main", "integration/s1": "sha-int"}

    def _record(self, call, args):
        self.calls.append((call, args))

    def read_head(self, ref):
        self._record("read_head", (ref,))
        return self.heads.get(ref, "sha-" + str(ref))

    def tree_of(self, rev):
        self._record("tree_of", (rev,))
        return "tree-" + str(rev)

    def read_blob(self, rev, path):
        self._record("read_blob", (rev, path))
        return b"blob"

    def compare(self, base_ref, head_ref):
        self._record("compare", (base_ref, head_ref))
        return ifc.Compare(base_ref=base_ref, head_ref=head_ref, up_to_date=True)

    def create_branch(self, name, rev, intent_key):
        self._record("create_branch", (name, rev, intent_key))
        return ifc.RefWrite(ref=name, sha=rev, created=True, key=intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        self._record("update_branch", (name, rev, expected_sha, intent_key))
        return ifc.RefWrite(ref=name, sha=rev, created=False, key=intent_key)

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        self._record("open_pr", (head_ref, base_ref, title, body, intent_key))
        return 7

    def pr_state(self, number):
        self._record("pr_state", (number,))
        return ifc.PrView(repo="example/repo", number=number, head_ref="topic",
                          head_sha="sha-head", base_ref="integration/s1",
                          base_sha="sha-base", author_id="agent",
                          state="open", mergeable=True)

    def merge(self, number, expected_head, expected_base, message, intent_key):
        self._record("merge", (number, expected_head, expected_base, message,
                               intent_key))
        return "sha-merge"

    def post_check(self, sha, name, state, summary, intent_key):
        self._record("post_check", (sha, name, state, summary, intent_key))
        return ifc.Delivery("written", key=intent_key, remote_id="CK-1")

    def approve(self, number, expected_head, intent_key):
        self._record("approve", (number, expected_head, intent_key))
        return ifc.Delivery("written", key=intent_key, remote_id="AP-1")

    def revoke_approval(self, number, intent_key):
        self._record("revoke_approval", (number, intent_key))
        return ifc.Delivery("written", key=intent_key, remote_id="RV-1")

    def lookup_by_key(self, intent_key):
        self._record("lookup_by_key", (intent_key,))
        return ifc.Found(key=intent_key, remote_id="7", kind="pr")

    def list_prs(self, base_ref):
        self._record("list_prs", (base_ref,))
        return []

    def read_pr_comments(self, number):
        self._record("read_pr_comments", (number,))
        return []

    def required_checks(self, ref):
        self._record("required_checks", (ref,))
        return []

    def read_settings(self, ref):
        self._record("read_settings", (ref,))
        return [ifc.SettingView("pr_only", "present")]

    def runs_for_commit(self, repo, sha):
        self._record("runs_for_commit", (repo, sha))
        return []

    def read_run(self, run_id):
        self._record("read_run", (run_id,))
        return ifc.RunView(run_id=run_id, sha="sha", status="success")

    def validate_delivery(self, repo, number, expected):
        self._record("validate_delivery", (repo, number, expected))
        return expected


TRACKER_WRITES = ("comment", "transition", "publish_plan", "set_field")
CODE_HOST_WRITES = ("create_branch", "update_branch", "open_pr", "merge",
                    "post_check", "approve", "revoke_approval")
CODE_HOST_READS = ("read_head", "tree_of", "read_blob", "compare", "pr_state",
                   "lookup_by_key", "list_prs", "read_pr_comments",
                   "required_checks", "read_settings", "runs_for_commit",
                   "read_run", "validate_delivery")


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-outbound-gate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = self.tmp / "state" / "control.db"
        self.conn = store.open_store(self.db, create=True)
        self.addCleanup(self._close, self.conn)
        self.json_path = self.tmp / "state" / "incidents.json"
        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        self.json_path.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                              "incidents": []}), encoding="utf-8")
        incidents_migrate.import_json(self.conn, self.json_path)
        self.scanner = None
        self.tracker = RecordingTracker()
        self.host = RecordingCodeHost()

    def _close(self, conn):
        try:
            conn.close()
        except Exception:
            pass

    def gate(self, policy=PERMISSIVE, lane="s1/a", conn=None, scanner=None,
             scan_timeout=10.0):
        return gate_mod.OutboundGate(conn=conn if conn is not None else self.conn,
                                     lane=lane, policy=policy,
                                     scanner=scanner if scanner is not None
                                     else self.scanner,
                                     scan_timeout=scan_timeout)

    def fresh_gate(self, **options):
        return self.gate(policy=FAIL_CLOSED, **options)

    def count_full_opens(self):
        import incidents_store as incident_store
        real = incident_store.open_store
        calls = {"n": 0}

        def counted(*args, **kwargs):
            calls["n"] += 1
            return real(*args, **kwargs)

        incident_store.open_store = counted
        self.addCleanup(setattr, incident_store, "open_store", real)
        return calls

    def open_incident(self, lane="s1/a", conn=None):
        (conn or self.conn).execute(
            "INSERT INTO incidents(id, lane, target, rules, status, opened_at) "
            "VALUES('INC-1', ?, 'logs/wire.jsonl', '[\"aws-access-key-id\"]', "
            "'open', '2026-12-21T00:00:00')", (lane,))

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class Policy(_Base):
    """`sto-6-outbound-write-policy-pair`: one policy blocks, one permits."""

    def test_a_fail_closed_policy_blocks_and_a_permitting_one_passes(self):
        body = "deploy note " + synthetic("aws")
        blocked = self.gate(policy=FAIL_CLOSED)
        self.refused("policy_refused", blocked.gated_tracker(self.tracker).comment,
                     "PROJ-1", body, "bvh:1")
        self.assertEqual(self.tracker.calls, [])

        permitted = self.gate(policy=PERMISSIVE)
        delivery = permitted.gated_tracker(self.tracker).comment(
            "PROJ-1", body, "bvh:1")
        self.assertEqual(delivery.state, "written")
        self.assertEqual(self.tracker.calls,
                         [("comment", ("PROJ-1", body, "bvh:1"))])

    def test_a_clean_body_passes_a_fail_closed_policy(self):
        delivery = self.gate(policy=FAIL_CLOSED).gated_tracker(
            self.tracker).comment("PROJ-1", "all tests green", "bvh:1")
        self.assertEqual(delivery.state, "written")

    def test_a_policy_of_the_wrong_shape_refuses(self):
        for policy in ("fail closed please", {"scan": "secret-engine/v1"},
                       {"scan": "secret-engine/v1", "fail_closed": "true"},
                       {"scan": "secret-engine/v1", "fail_closed": True,
                        "unknown_key": 1}):
            with self.subTest(policy=policy):
                self.tracker = RecordingTracker()
                gate = self.gate(policy=policy)
                self.refused("policy_refused",
                             gate.gated_tracker(self.tracker).comment,
                             "PROJ-1", "body", "bvh:1")
                self.assertEqual(self.tracker.calls, [])

    def test_a_policy_naming_an_unwired_scan_is_refused(self):
        gate = self.gate(policy={"scan": "allow", "hosts": ["example.invalid"]})
        self.refused("policy_refused", gate.gated_tracker(self.tracker).comment,
                     "PROJ-1", "body", "bvh:1")
        self.assertEqual(self.tracker.calls, [])

    def test_no_policy_refuses_every_write(self):
        gate = self.gate(policy=None)
        exc = self.refused("gate_unwired",
                           gate.gated_tracker(self.tracker).comment,
                           "PROJ-1", "body", "bvh:1")
        self.assertIn("data_policy", str(exc))
        self.assertEqual(self.tracker.calls, [])

    def test_a_scanner_that_raises_withholds_its_own_message(self):
        """A scanner error can quote the body; only its kind and type survive."""
        body = "note " + synthetic("openai")
        fragment = body[-16:]
        self.assertTrue(fragment.isalnum())

        class Echo:
            def scan(self, op, target, body=None, policy=None):
                raise RuntimeError("cannot read: " + fragment)

        gate = self.gate(policy=FAIL_CLOSED, scanner=Echo())
        exc = self.refused("policy_refused",
                           gate.gated_tracker(self.tracker).comment,
                           "PROJ-1", body, "bvh:1")
        self.assertNotIn(fragment, str(exc))
        self.assertIn("scanner_error", str(exc))
        self.assertEqual(self.tracker.calls, [])

    def test_a_refusal_never_carries_the_outbound_text(self):
        body = "note " + synthetic("openai")
        scanner = RecordingScanner(explode=True)
        gate = self.gate(policy=FAIL_CLOSED, scanner=scanner)
        exc = self.refused("policy_refused",
                           gate.gated_tracker(self.tracker).comment,
                           "PROJ-1", body, "bvh:1")
        self.assertNotIn(body, str(exc))
        self.assertNotIn(body[len("note "):], str(exc))
        self.assertEqual(self.tracker.calls, [])

    def test_a_scanner_answer_that_is_not_an_explicit_yes_refuses(self):
        class Ambiguous:
            allowed = "yes"
            reason = "maybe"

        gate = self.gate(policy=PERMISSIVE,
                         scanner=lambda *a, **k: Ambiguous())
        self.refused("policy_refused", gate.gated_tracker(self.tracker).comment,
                     "PROJ-1", "body", "bvh:1")

    def test_a_ticket_key_in_a_comment_blocks_nothing(self):
        delivery = self.gate(policy=FAIL_CLOSED).gated_tracker(
            self.tracker).comment("PROJ-1", "refs PROJ-1234 and ABC-7", "bvh:1")
        self.assertEqual(delivery.state, "written")


class OrderTest(_Base):
    """The incident gate is asked first, and it fails closed."""

    def test_the_incident_gate_is_asked_before_the_scan_and_the_adapter(self):
        self.open_incident()
        scanner = RecordingScanner(explode=True)
        gate = self.gate(policy=PERMISSIVE, scanner=scanner)
        exc = self.refused("lane_blocked", gate.gated_tracker(self.tracker).comment,
                           "PROJ-1", "body", "bvh:1")
        self.assertIn("INC-1", str(exc))
        self.assertEqual(scanner.calls, [])
        self.assertEqual(self.tracker.calls, [])

    def test_another_lane_is_not_blocked_by_its_sibling_incident(self):
        self.open_incident(lane="s1/a")
        delivery = self.gate(lane="s1/b").gated_tracker(self.tracker).comment(
            "PROJ-1", "body", "bvh:1")
        self.assertEqual(delivery.state, "written")

    def test_an_unmigrated_store_blocks_every_write(self):
        fresh = self.tmp / "state2" / "control.db"
        conn = store.open_store(fresh, create=True)
        self.addCleanup(self._close, conn)
        gate = self.gate(conn=conn)
        exc = self.refused("lane_blocked", gate.gated_tracker(self.tracker).comment,
                           "PROJ-1", "body", "bvh:1")
        self.assertIn("incidents_unmigrated", str(exc))
        self.assertEqual(self.tracker.calls, [])

    def test_an_unreadable_store_blocks_every_write(self):
        conn = store.open_store(self.db, create=True)
        conn.close()
        gate = self.gate(conn=conn)
        self.refused("lane_blocked", gate.gated_tracker(self.tracker).comment,
                     "PROJ-1", "body", "bvh:1")
        self.assertEqual(self.tracker.calls, [])

    def test_a_store_missing_the_incident_tables_blocks_every_write(self):
        conn = store.open_store(self.db, create=True)
        self.addCleanup(self._close, conn)
        conn.execute("DROP TABLE incidents")
        gate = self.gate(conn=conn)
        self.refused("lane_blocked", gate.gated_tracker(self.tracker).comment,
                     "PROJ-1", "body", "bvh:1")
        self.assertEqual(self.tracker.calls, [])

    def test_a_gate_without_a_lane_refuses(self):
        gate = self.gate(lane="")
        self.refused("gate_unwired", gate.gated_tracker(self.tracker).comment,
                     "PROJ-1", "body", "bvh:1")
        self.assertEqual(self.tracker.calls, [])

    def test_a_gate_without_a_store_refuses(self):
        gate = gate_mod.OutboundGate(conn=None, lane="s1/a", policy=PERMISSIVE,
                                     scanner=self.scanner)
        self.refused("gate_unwired", gate.gated_tracker(self.tracker).comment,
                     "PROJ-1", "body", "bvh:1")
        self.assertEqual(self.tracker.calls, [])

    def test_a_gate_without_an_adapter_refuses(self):
        gate = self.gate()
        with self.assertRaises(gate_mod.OutboundGateRefused):
            gate.gated_tracker(None)


class WritesTest(_Base):
    """Every write of both interfaces is gated; every read is not."""

    def tracker_calls(self, name, secret):
        return {
            "comment": ("PROJ-1", "body " + secret, "bvh:1"),
            "transition": ("PROJ-1", "REVIEW", "note " + secret, "bvh:2"),
            "publish_plan": ("PROJ-1", ifc.PlanView(locator="comment:1",
                                                    digest="d", version="v1",
                                                    body="plan " + secret),
                             "v1", "bvh:3"),
            "set_field": ("PROJ-1", "assignment", "assignment " + secret,
                          "0", "bvh:4"),
        }[name]

    def test_every_tracker_write_is_scanned(self):
        for name in TRACKER_WRITES:
            with self.subTest(write=name):
                secret = synthetic("aws")
                self.scanner = RecordingScanner()
                self.tracker = RecordingTracker()
                gate = self.gate(policy=FAIL_CLOSED)
                call = getattr(gate.gated_tracker(self.tracker), name)
                self.refused("policy_refused", call,
                             *self.tracker_calls(name, secret))
                self.assertEqual(self.tracker.calls, [])
                self.assertTrue(self.scanner.calls)
                for op, target, body in self.scanner.calls:
                    self.assertEqual(op, "write")
                    self.assertTrue(target.startswith("TrackerAdapter."), target)
                self.assertTrue(any(secret in str(body)
                                    for _op, _target, body in self.scanner.calls))

    def code_host_calls(self, name, secret):
        key = "bvh:9"
        return {
            "create_branch": ("topic", "rev", key),
            "update_branch": ("topic", "rev", "old", key),
            "open_pr": ("topic", "integration/s1", secret, secret, key),
            "merge": (7, "head", "base", secret, key),
            "post_check": ("sha", "bar", "success", secret, key),
            "approve": (7, "head", key),
            "revoke_approval": (7, key),
        }[name]

    def test_every_code_host_write_is_scanned(self):
        """Every argument is scanned, and no write has a clean path round it."""
        for name in CODE_HOST_WRITES:
            with self.subTest(write=name):
                self.scanner = RecordingScanner()
                self.host = RecordingCodeHost()
                gate = self.gate(policy=FAIL_CLOSED)
                call = getattr(gate.gated_code_host(self.host), name)
                call(*self.code_host_calls(name, "a note"))
                self.assertTrue(self.scanner.calls)
                for op, target, body in self.scanner.calls:
                    self.assertEqual(op, "write")
                    self.assertTrue(target.startswith("CodeHost."), target)
                self.assertEqual(len(self.host.calls), 1)

    def test_a_blocked_lane_writes_nothing_on_either_interface(self):
        """The incident gate is in front of every write, text or not."""
        self.open_incident()
        gate = self.gate(policy=PERMISSIVE)
        tracker = gate.gated_tracker(self.tracker)
        host = gate.gated_code_host(self.host)
        for name in TRACKER_WRITES:
            with self.subTest(write=name):
                self.refused("lane_blocked", getattr(tracker, name),
                             *self.tracker_calls(name, "a note"))
        for name in CODE_HOST_WRITES:
            with self.subTest(write=name):
                self.refused("lane_blocked", getattr(host, name),
                             *self.code_host_calls(name, "a note"))
        self.assertEqual(self.tracker.calls, [])
        self.assertEqual(self.host.calls, [])

    def test_a_secret_in_any_carried_text_blocks_its_write(self):
        for name in ("open_pr", "merge", "post_check"):
            with self.subTest(write=name):
                secret = synthetic("aws")
                self.host = RecordingCodeHost()
                gate = self.gate(policy=FAIL_CLOSED)
                call = getattr(gate.gated_code_host(self.host), name)
                self.refused("policy_refused", call,
                             *self.code_host_calls(name, secret))
                self.assertEqual(self.host.calls, [])

    def test_the_pr_title_and_body_are_the_text_that_is_scanned(self):
        secret = synthetic("aws")
        self.scanner = RecordingScanner()
        gate = self.gate(policy=FAIL_CLOSED)
        self.refused("policy_refused",
                     gate.gated_code_host(self.host).open_pr,
                     "topic", "integration/s1", "title " + secret, "clean", "bvh:1")
        titles = [entry[2] for entry in self.scanner.calls
                  if entry[1].endswith(".title")]
        self.assertEqual(len(titles), 1)
        self.assertIn(secret, titles[0])

    def test_every_read_is_not_scanned(self):
        self.scanner = RecordingScanner()
        gate = self.gate(policy=FAIL_CLOSED)
        tracker = gate.gated_tracker(self.tracker)
        tracker.read_ticket("PROJ-1")
        tracker.list_ready({"keys": ["PROJ-1"]})
        tracker.read_comments("PROJ-1")
        tracker.read_plan("PROJ-1")
        tracker.read_settings()
        tracker.read_field("PROJ-1", "assignment")
        tracker.validate_delivery("PROJ-1", ifc.Delivery("written", key="bvh:1"))
        host = gate.gated_code_host(self.host)
        for name in CODE_HOST_READS:
            with self.subTest(read=name):
                if name == "validate_delivery":
                    host.validate_delivery("example/repo", 7, "x")
                elif name == "read_blob":
                    host.read_blob("main", "AGENTS.md")
                elif name == "compare":
                    host.compare("integration/s1", "topic")
                elif name == "runs_for_commit":
                    host.runs_for_commit("example/repo", "sha")
                elif name in ("pr_state", "read_pr_comments"):
                    getattr(host, name)(7)
                else:
                    getattr(host, name)("main")
        self.assertEqual(self.scanner.calls, [])

    def test_the_intent_key_reaches_the_adapter_unchanged(self):
        gate = self.gate(policy=PERMISSIVE)
        gate.gated_tracker(self.tracker).comment("PROJ-1", "body", "bvh:intent-7")
        self.assertEqual(self.tracker.calls,
                         [("comment", ("PROJ-1", "body", "bvh:intent-7"))])

    def test_a_documented_refusal_from_the_adapter_is_not_masked(self):
        gate = self.gate(policy=PERMISSIVE)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            gate.gated_tracker(self.tracker).comment("PROJ-1", "body", "")
        self.assertEqual(caught.exception.code, ifc.INTENT_KEY_REQUIRED)


class SurfaceTest(_Base):
    """No method of either interface is reachable without the gate."""

    def test_the_tracker_proxy_has_exactly_the_frozen_methods(self):
        gated = self.gate().gated_tracker(self.tracker)
        for method in ifc.INTERFACE_METHODS["TrackerAdapter"]:
            self.assertTrue(callable(getattr(gated, method, None)), method)
        public = {name for name in vars(type(gated))
                  if not name.startswith("_") and callable(getattr(type(gated), name))}
        self.assertEqual(public, set(ifc.INTERFACE_METHODS["TrackerAdapter"]))
        self.assertEqual({name for name in vars(gated) if not name.startswith("_")},
                         set())

    def test_the_code_host_proxy_has_exactly_the_frozen_methods(self):
        gated = self.gate().gated_code_host(self.host)
        contract_suite.check_method_set(self, "CodeHost", gated)
        public = {name for name in vars(type(gated))
                  if not name.startswith("_") and callable(getattr(type(gated), name))}
        self.assertEqual(public, set(ifc.INTERFACE_METHODS["CodeHost"]))
        self.assertEqual({name for name in vars(gated) if not name.startswith("_")},
                         set())

    def test_a_missing_adapter_refuses_every_call(self):
        with self.assertRaises(gate_mod.OutboundGateRefused):
            self.gate().gated_code_host(None)


class ContractTest(_Base):
    """The frozen contract suite, in `implemented` mode, on the gated adapter.

    The gate stands in for an adapter, so it must present the adapter's whole
    surface and must neither refuse a valid call nor swallow a documented
    refusal. The double behind it is test code; the gate is the implementation
    under test.
    """

    def fresh_tracker(self):
        """One gated adapter on its own migrated store; the suite seeds itself.

        The double is the repository's strict one (`adapter_doubles.StrictTracker`):
        the gate's contract leg needs an adapter that meets the whole suite,
        scenarios and their fixtures included, so that a failure here is the
        gate's and not the double's.
        """
        tmp = Path(tempfile.mkdtemp(prefix="bvh-outbound-gate-contract-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        conn = store.open_store(tmp / "control.db", create=True)
        self.addCleanup(self._close, conn)
        source = tmp / "incidents.json"
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": []}), encoding="utf-8")
        incidents_migrate.import_json(conn, source)
        contract_suite.seed(conn)
        gate = gate_mod.OutboundGate(conn=conn, lane="s1/a", policy=PERMISSIVE)
        inner = adapter_doubles.StrictTracker()
        proxy = gate.gated_tracker(inner)
        proxy.contract_seed = inner.contract_seed
        return proxy

    def test_the_gated_tracker_adapter_meets_the_frozen_contract(self):
        contract_suite.check_interface(
            self, "TrackerAdapter", impl=self.fresh_tracker(),
            expect="implemented", factory=self.fresh_tracker)

    def test_the_gated_code_host_passes_a_merge_through_and_still_pins_nothing_itself(self):
        """The gate does not add a merge rule; S5's adapter owns pinning."""
        gate = self.gate(policy=PERMISSIVE)
        merged = gate.gated_code_host(self.host).merge(7, "head", "base", "m",
                                                       "bvh:1")
        self.assertEqual(merged, "sha-merge")
        self.assertEqual(self.host.calls,
                         [("merge", (7, "head", "base", "m", "bvh:1"))])


# ---------------------------------------------------------------------------
# Round 2: raw per-field scanning, every argument, exact types, the snapshot,
# the scanner, the lane identity and a refusal that carries no outbound text.
# ---------------------------------------------------------------------------

TRACKER_WRITES = ("comment", "transition", "publish_plan", "set_field")
CODE_HOST_WRITES = ("create_branch", "update_branch", "open_pr", "merge",
                    "post_check", "approve", "revoke_approval")
WRITES = {"TrackerAdapter": TRACKER_WRITES, "CodeHost": CODE_HOST_WRITES}

TEXT_CARRYING = (("TrackerAdapter", "comment", "body"),
                 ("TrackerAdapter", "transition", "source_id"),
                 ("TrackerAdapter", "publish_plan", "plan.body"),
                 ("TrackerAdapter", "set_field", "value"),
                 ("CodeHost", "open_pr", "title"),
                 ("CodeHost", "open_pr", "body"),
                 ("CodeHost", "merge", "message"),
                 ("CodeHost", "post_check", "summary"))


def kwargs_for(name):
    """Valid keyword arguments for one write, named as the frozen interface names them."""
    return {
        "comment": dict(key="PROJ-1", body="body", intent_key="bvh:1"),
        "transition": dict(key="PROJ-1", state="REVIEW", source_id="src",
                           intent_key="bvh:1"),
        "publish_plan": dict(
            key="PROJ-1",
            plan=ifc.PlanView(locator="comment:1", digest="d", version="v1",
                              body="plan"),
            expected_version="v1", intent_key="bvh:1"),
        "set_field": dict(key="PROJ-1", field="assignment", value="v",
                          expected_version="0", intent_key="bvh:1"),
        "create_branch": dict(name="topic", rev="rev", intent_key="bvh:1"),
        "update_branch": dict(name="topic", rev="rev", expected_sha="old",
                              intent_key="bvh:1"),
        "open_pr": dict(head_ref="topic", base_ref="integration/s1", title="t",
                        body="b", intent_key="bvh:1"),
        "merge": dict(number=7, expected_head="head",
                      expected_base="base", message="m", intent_key="bvh:1"),
        "post_check": dict(sha="sha", name="bar", state="success",
                           summary="s", intent_key="bvh:1"),
        "approve": dict(number=7, expected_head="head", intent_key="bvh:1"),
        "revoke_approval": dict(number=7, intent_key="bvh:1"),
    }[name]


def put(kwargs, dotted, value):
    """Set a (possibly nested) keyword argument, rebuilding the record."""
    parts = dotted.split(".")
    if len(parts) == 1:
        kwargs[parts[0]] = value
        return
    outer, inner = parts
    kwargs[outer] = dataclasses.replace(kwargs[outer], **{inner: value})


def _is_optional_str(annotation):
    origin = typing.get_origin(annotation)
    if origin is not typing.Union:
        return False
    args = typing.get_args(annotation)
    return len(args) == 2 and str in args and type(None) in args


def text_parameters(interface, name):
    """Every text an argument of this write carries, derived from the interface."""
    function = getattr(getattr(ifc, interface), name)
    out = []
    for parameter in list(inspect.signature(function).parameters.values())[1:]:
        if parameter.annotation is str:
            out.append(parameter.name)
        elif dataclasses.is_dataclass(parameter.annotation):
            for field in dataclasses.fields(parameter.annotation):
                if field.type is str or _is_optional_str(field.type):
                    out.append(f"{parameter.name}.{field.name}")
    return out


def positive_control():
    """A key-shaped value no rule allows (an invented, runtime-built key)."""
    return synthetic("aws")


class _WriteCase(_Base):
    def _wait_for_scan_slot(self):
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                self.write("TrackerAdapter", "comment", kwargs_for("comment"))
                return
            except gate_mod.OutboundGateRefused:
                time.sleep(0.05)
        self.fail("the scan slot never came free")

    def proxy(self, interface, name, policy=FAIL_CLOSED, scanner=None,
              scan_timeout=10.0, lane="s1/a"):
        gate = self.gate(policy=policy, scanner=scanner,
                         scan_timeout=scan_timeout, lane=lane)
        if interface == "TrackerAdapter":
            inner = RecordingTracker()
            return gate.gated_tracker(inner), inner
        inner = RecordingCodeHost()
        return gate.gated_code_host(inner), inner

    def write(self, interface, name, kwargs, **options):
        proxy, inner = self.proxy(interface, name, **options)
        return getattr(proxy, name)(**kwargs), inner


class RawTextTest(_WriteCase):
    """B1: the scanner sees the text as it will be sent, never a JSON rendering."""

    PLACEMENTS = (
        ("start", lambda secret: secret),
        ("after LF", lambda secret: "keys:\n" + secret),
        ("after CRLF", lambda secret: "keys:\r\n" + secret),
        ("after tab", lambda secret: "keys:\t" + secret),
        ("inside api_key", lambda secret: 'api_key="' + secret + '"'),
        ("after bearer and a newline", lambda secret: "bearer\n" + secret),
        ("at the end", lambda secret: "x " + secret),
    )

    def test_a_secret_at_any_position_of_a_text_field_blocks(self):
        for interface, name, field in TEXT_CARRYING:
            for label, place in self.PLACEMENTS:
                with self.subTest(write=name, field=field, at=label):
                    secret = synthetic("aws")
                    kwargs = kwargs_for(name)
                    put(kwargs, field, place(secret))
                    with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                        self.write(interface, name, kwargs)
                    self.assertEqual(caught.exception.code, "policy_refused")
                    self.assertNotIn(secret, str(caught.exception))
                    self.assertNotIn(secret, repr(getattr(caught.exception,
                                                          "target", "")))

    def test_the_usual_key_shapes_are_blocked_in_every_field(self):
        fragments = (
            ('api_key="' + uuid.uuid4().hex[:28] + 'zz"'),
            ("client_secret: '" + uuid.uuid4().hex[:28] + "zz'"),
            ("bearer\n" + uuid.uuid4().hex + uuid.uuid4().hex[:8]),
            ("a\n" + synthetic("openai")),
        )
        for interface, name, field in TEXT_CARRYING:
            for fragment in fragments:
                with self.subTest(write=name, field=field):
                    kwargs = kwargs_for(name)
                    put(kwargs, field, fragment)
                    with self.assertRaises(gate_mod.OutboundGateRefused):
                        self.write(interface, name, kwargs)

    def test_a_clean_text_in_every_field_passes(self):
        for interface, name, field in TEXT_CARRYING:
            with self.subTest(write=name, field=field):
                kwargs = kwargs_for(name)
                put(kwargs, field, "a clean line\nwith a second line")
                _, inner = self.write(interface, name, kwargs)
                self.assertEqual(len(inner.calls), 1)

    def test_a_secret_split_across_two_fields_is_caught_by_the_join(self):
        """No single field carries the shape; the call does (bearer + newline + token)."""
        token = uuid.uuid4().hex + uuid.uuid4().hex[:8]
        kwargs = kwargs_for("open_pr")
        kwargs["title"] = "bearer"
        kwargs["body"] = token
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("CodeHost", "open_pr", kwargs)
        self.assertEqual(caught.exception.code, "policy_refused")
        self.assertIn("all", caught.exception.reason)

    def test_a_large_field_is_scanned_to_its_end(self):
        secret = synthetic("aws")
        kwargs = kwargs_for("comment")
        kwargs["body"] = "a b\n" * 500000 + secret
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("TrackerAdapter", "comment", kwargs)
        self.assertEqual(caught.exception.code, "policy_refused")


class ArgumentScanTest(_WriteCase):
    """B2: every argument of every write is scanned or a checked non-text value."""

    def test_every_argument_of_every_write_is_scanned(self):
        self.assertEqual(set(WRITES), {"TrackerAdapter", "CodeHost"})
        covered = 0
        for interface, names in WRITES.items():
            for name in names:
                fields = text_parameters(interface, name)
                self.assertTrue(fields, f"{name} carries no text?")
                for field in fields:
                    with self.subTest(write=name, field=field):
                        secret = positive_control()
                        kwargs = kwargs_for(name)
                        put(kwargs, field, secret)
                        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                            self.write(interface, name, kwargs)
                        self.assertEqual(caught.exception.code, "policy_refused")
                        self.assertIn(field.split(".")[-1], str(caught.exception))
                        covered += 1
        self.assertGreaterEqual(covered, 25)

    def test_every_write_method_is_classified(self):
        for interface, methods in ifc.DOCUMENTED_REFUSALS.items():
            if interface not in WRITES:
                continue
            for method in methods:
                with self.subTest(interface=interface, method=method):
                    self.assertIn(method, WRITES[interface] + self.reads(interface))

    def reads(self, interface):
        return {"TrackerAdapter": ("read_ticket", "list_ready", "lookup_by_key",
                                   "read_comments", "read_plan", "read_settings",
                                   "read_field", "validate_delivery"),
                "CodeHost": ("read_head", "tree_of", "read_blob", "compare",
                             "pr_state", "lookup_by_key", "list_prs",
                             "read_pr_comments", "required_checks",
                             "read_settings", "runs_for_commit", "read_run",
                             "validate_delivery")}[interface]

    def test_a_non_text_argument_of_the_wrong_type_is_refused(self):
        for name in ("merge", "approve", "revoke_approval"):
            for value in ("7", 7.0, True, None, b"7", [7]):
                with self.subTest(write=name, value=value):
                    kwargs = kwargs_for(name)
                    kwargs["number"] = value
                    with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                        self.write("CodeHost", name, kwargs)
                    self.assertEqual(caught.exception.code, "text_invalid")
                    self.assertIn("number", str(caught.exception))


class ExactTextTest(_WriteCase):
    """S6: text is `str` exactly, and what is sent is the scanned snapshot."""

    def test_a_value_that_is_not_str_exactly_is_refused(self):
        class SubText(str):
            def __str__(self):
                return "clean"

        class Object:
            def __str__(self):
                return "clean"

            text = "x"

        values = (b"bytes", bytearray(b"bytes"), (c for c in "gen"), SubText("x"),
                  Object(), {"a": ["x"]}, ["x"], 5, 5.0, True, None,
                  "\ud800")
        for value in values:
            with self.subTest(value=type(value).__name__):
                kwargs = kwargs_for("comment")
                kwargs["body"] = value
                with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                    self.write("TrackerAdapter", "comment", kwargs)
                self.assertEqual(caught.exception.code, "text_invalid")
                self.assertIn("body", str(caught.exception))

    def test_the_record_is_rebuilt_and_not_the_callers_object(self):
        plan = ifc.PlanView(locator="comment:1", digest="d", version="v1",
                            body="body")
        sent = {}

        class Tracker(RecordingTracker):
            def publish_plan(self, key, plan, expected_version, intent_key):
                sent["plan"] = plan
                return super().publish_plan(key, plan, expected_version,
                                            intent_key)

        gate = self.gate(policy=FAIL_CLOSED)
        gate.gated_tracker(Tracker()).publish_plan("PROJ-1", plan, "v1", "bvh:1")
        self.assertEqual(sent["plan"], plan)
        self.assertIsNot(sent["plan"], plan)
        self.assertIs(type(sent["plan"]), ifc.PlanView)

    def test_an_object_that_is_not_the_declared_record_is_refused(self):
        class Flip:
            version = "v1"
            digest = "d"
            locator = "l"

            @property
            def body(self):
                return "clean"

        gate = self.gate(policy=FAIL_CLOSED)
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            gate.gated_tracker(RecordingTracker()).publish_plan(
                "PROJ-1", Flip(), "v1", "bvh:1")
        self.assertEqual(caught.exception.code, "text_invalid")


class ScannerTest(_WriteCase):
    """S8: no policy refuses every write; a broken or slow scanner refuses."""

    def test_no_policy_refuses_even_with_an_injected_scanner(self):
        allow = lambda *a, **k: outbound_scan.Verdict(True, "")  # noqa: E731
        for policy, code in ((None, "gate_unwired"),
                             ({"scan": "allow", "hosts": ["example.invalid"]},
                              "policy_refused"),
                             ({"scan": "secret-engine/v1"}, "policy_refused")):
            with self.subTest(policy=policy):
                with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                    self.write("TrackerAdapter", "comment",
                               kwargs_for("comment"), policy=policy,
                               scanner=allow)
                self.assertEqual(caught.exception.code, code)
                self.assertIn("data_policy", str(caught.exception))

    def test_a_scanner_that_raises_carries_no_message(self):
        secret = synthetic("openai")
        fragment = secret[-16:]
        self.assertTrue(fragment.isalnum())

        class Echo:
            def scan(self, op, target, body=None, policy=None):
                raise RuntimeError("cannot read: " + fragment)

        kwargs = kwargs_for("comment")
        kwargs["body"] = "note " + secret
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("TrackerAdapter", "comment", kwargs, scanner=Echo())
        exc = caught.exception
        for text in (str(exc), exc.reason, exc.target, repr(exc), str(exc.args)):
            self.assertNotIn(fragment, text)
            self.assertNotIn(secret, text)
        self.assertIn("scanner_error", exc.reason)

    def test_a_scanner_that_never_answers_refuses_on_the_timeout(self):
        import threading
        release = threading.Event()

        class Slow:
            def scan(self, op, target, body=None, policy=None):
                release.wait(5)
                return outbound_scan.Verdict(True, "")

        started = time.time()
        try:
            with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                self.write("TrackerAdapter", "comment", kwargs_for("comment"),
                           scanner=Slow(), scan_timeout=0.2)
        finally:
            release.set()
        elapsed = time.time() - started
        self.assertLess(elapsed, 3.0)
        self.assertEqual(caught.exception.code, "policy_refused")
        self.assertIn("scan_timeout", str(caught.exception))
        self._wait_for_scan_slot()



    def test_a_scan_that_breaks_after_its_policy_was_valid_is_refused(self):
        real = outbound_scan.scanner_for
        calls = {"n": 0}

        def flaky(policy):
            calls["n"] += 1
            if calls["n"] == 1:
                return real(policy)
            raise RuntimeError("the engine vanished")

        with mock.patch.object(outbound_scan, "scanner_for", flaky):
            with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                self.write("TrackerAdapter", "comment", kwargs_for("comment"))
        self.assertEqual(caught.exception.code, "policy_refused")
        self.assertIn("scanner_error", str(caught.exception))
        self.assertNotIn("the engine vanished", str(caught.exception))

    def test_a_scanner_that_answers_an_unexpected_shape_refuses(self):
        class Odd:
            allowed = "yes"
            reason = "maybe"

        for answer in (None, "yes", Odd(), object()):
            with self.subTest(answer=type(answer).__name__):
                with self.assertRaises(gate_mod.OutboundGateRefused):
                    self.write("TrackerAdapter", "comment",
                               kwargs_for("comment"),
                               scanner=lambda *a, **k: answer)
        _, inner = self.write("TrackerAdapter", "comment", kwargs_for("comment"),
                              scanner=lambda *a, **k: outbound_scan.Verdict(True, ""))
        self.assertEqual(len(inner.calls), 1)


class LaneIdentityTest(_WriteCase):
    """S7: the lane is compared the way the store compares it, and re-read late."""

    def test_an_odd_lane_is_refused_rather_than_read_as_another(self):
        self.open_incident(lane="s1/a")
        for lane in ("s1/a ", " s1/a", "s1/a\n", "s1/a b", "s1/\ta",
                     "s1\\a", "s1//a", "/s1/a", "s1/a/", "s1/a/../b"):
            with self.subTest(lane=lane):
                with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                    self.write("TrackerAdapter", "comment",
                               kwargs_for("comment"), lane=lane)
                self.assertEqual(caught.exception.code, "lane_invalid",
                                 str(caught.exception))
                self.assertNotIn("INC-1", str(caught.exception))
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("TrackerAdapter", "comment", kwargs_for("comment"),
                       lane="s1/a")
        self.assertEqual(caught.exception.code, "lane_blocked")

    def test_every_lane_name_this_sprint_uses_is_accepted(self):
        """Upper case is a lane name, not a fault (round 3, the lead's wording)."""
        names = ("s1/S2-P10", "s1/S2-IF", "s1/S2-MT", "s1/S-PLN", "s1/S-E2Ea",
                 "s1/S1a", "s1/S1b", "s1/S0", "s1/S-FX", "s1/S-FX-2", "s1/V1",
                 "s1/S11-inc", "s1/P01", "s1/P10", "r23/governor", "flash",
                 "k3", "s1/a", "s1/b", "s1/c", "s1/ledger", "s1/other",
                 "s1/scanner", "s1/x")
        for lane in names:
            with self.subTest(lane=lane):
                _, inner = self.write("TrackerAdapter", "comment",
                                      kwargs_for("comment"), lane=lane)
                self.assertEqual(len(inner.calls), 1)

    def test_a_case_twin_of_a_blocked_lane_is_refused_and_says_so(self):
        self.open_incident(lane="s1/S2-P10")
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("TrackerAdapter", "comment", kwargs_for("comment"),
                       lane="s1/s2-p10")
        self.assertEqual(caught.exception.code, "lane_case_ambiguous")
        self.assertIn("s1/S2-P10", str(caught.exception))
        self.assertIn("s1/s2-p10", str(caught.exception))
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("TrackerAdapter", "comment", kwargs_for("comment"),
                       lane="s1/S2-P10")
        self.assertEqual(caught.exception.code, "lane_blocked")
        _, inner = self.write("TrackerAdapter", "comment",
                              kwargs_for("comment"), lane="s1/S2-P11")
        self.assertEqual(len(inner.calls), 1)

    def test_a_lane_that_is_not_a_string_is_refused(self):
        for lane in (None, 5, b"s1/a", "", "   "):
            with self.subTest(lane=lane):
                with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                    self.write("TrackerAdapter", "comment",
                               kwargs_for("comment"), lane=lane)
                self.assertIn(caught.exception.code,
                              ("lane_invalid", "gate_unwired"))

    def test_an_incident_opened_during_the_scan_blocks_the_write(self):
        db = self.db

        opened = []

        class OpensAnIncident:
            def scan(self, op, target, body=None, policy=None):
                if not opened:
                    opened.append(True)
                    other = store.open_store(db)
                    other.execute(
                        "INSERT INTO incidents(id, lane, target, rules, "
                        "status, opened_at) VALUES('INC-9', 's1/a', 'x', '[]', "
                        "'open', 't')")
                    other.close()
                return outbound_scan.Verdict(True, "")

        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("TrackerAdapter", "comment", kwargs_for("comment"),
                       scanner=OpensAnIncident())
        self.assertEqual(caught.exception.code, "lane_blocked")
        self.assertIn("INC-9", str(caught.exception))

    def test_a_callers_old_read_transaction_does_not_hide_an_incident(self):
        self.conn.execute("BEGIN")
        self.conn.execute("SELECT COUNT(*) FROM incidents").fetchone()
        try:
            other = store.open_store(self.db)
            other.execute(
                "INSERT INTO incidents(id, lane, target, rules, status, "
                "opened_at) VALUES('INC-8', 's1/a', 'x', '[]', 'open', 't')")
            other.close()
            with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                self.write("TrackerAdapter", "comment", kwargs_for("comment"))
            self.assertEqual(caught.exception.code, "lane_blocked")
            self.assertIn("INC-8", str(caught.exception))
        finally:
            self.conn.execute("ROLLBACK")


def test_module(name):
    """The test module by name, whichever way discovery imported it."""
    import importlib
    import importlib.util
    for key in (name, "core.tests." + name, "tests." + name):
        if key in sys.modules:
            return sys.modules[key]
    path = ROOT / "core" / "tests" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name + "_by_pointer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DocumentPointersTest(_Base):
    """The tests the step plan names are tests that exist."""

    def test_every_test_named_in_the_step_plan_resolves(self):
        import re
        doc = (ROOT / "docs" / "steps" / "S2-P10.md").read_text(encoding="utf-8")
        pointers = re.findall(r"`(core/tests/(test_[a-z_]+)\.py)::"
                              r"([A-Za-z_][A-Za-z0-9_]*)\.(test_[a-z0-9_]+)`", doc)
        self.assertTrue(pointers, "the step plan names no test")
        for path, module_name, class_name, method in pointers:
            with self.subTest(test=f"{module_name}.{class_name}.{method}"):
                module = test_module(module_name)
                self.assertTrue(hasattr(module, class_name), class_name)
                self.assertTrue(callable(getattr(getattr(module, class_name),
                                                 method, None)), method)

    def test_the_names_the_step_documents_use_for_this_lane_resolve(self):
        """S2.md and S2-plan.json belong to S2-IF; the names they use for this
        lane's files must resolve here, and a mismatch is named, not fixed there."""
        import json
        import re
        sources = {"S2.md": (ROOT / "docs" / "steps" / "S2.md").read_text(
            encoding="utf-8")}
        plan = json.loads((ROOT / "docs" / "steps" / "S2-plan.json").read_text(
            encoding="utf-8"))
        sources["S2-plan.json"] = json.dumps(plan)
        mine = ("test_outbound_gate", "test_incidents_migrate")
        found = 0
        for label, text in sources.items():
            pattern = re.compile(r"(test_(?:outbound_gate|incidents_migrate))"
                                 r"(?:\.py)?::([A-Za-z_][A-Za-z0-9_]*)\."
                                 r"(test_[a-z0-9_]+)")
            for module_name, class_name, method in pattern.findall(text):
                if module_name not in mine:
                    continue
                found += 1
                with self.subTest(document=label,
                                  test=f"{class_name}.{method}"):
                    module = test_module(module_name)
                    self.assertTrue(hasattr(module, class_name),
                                    f"{label} names {class_name}, which {module_name} "
                                    f"does not define (S2-IF owns {label})")
                    self.assertTrue(callable(getattr(getattr(module, class_name),
                                                     method, None)),
                                    f"{label} names {class_name}.{method}")
        self.assertGreater(found, 0)


class StoreCostTest(_WriteCase):
    """S2: one full verification per gate object; each check reads cheaply."""

    def big_store(self, rows):
        conn = store.open_store(self.db, create=True)
        self.addCleanup(conn.close)
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT INTO incidents(id, lane, target, rules, status, opened_at, "
            "closed_at, close_record, close_source_id) VALUES(?, 'closed', ?, "
            "'[]', 'closed', 't', 't', ?, 'C-1')",
            ((f"B{i}", f"t{i}", "record " * 120) for i in range(rows)))
        conn.execute("COMMIT")
        return conn


    def test_the_store_is_fully_verified_once_per_gate(self):
        calls = self.count_full_opens()
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        for index in range(20):
            tracker.comment("PROJ-1", "body", f"bvh:{index}")
        self.assertEqual(calls["n"], 1)

    def test_a_replaced_store_is_verified_again(self):
        other = self.tmp / "other" / "control.db"
        conn = store.open_store(other, create=True)
        (self.tmp / "other" / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        import incidents_migrate as migrate
        migrate.import_json(conn)
        conn.close()
        calls = self.count_full_opens()
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:1")
        self.assertEqual(calls["n"], 1)
        self.conn.close()
        for side in ("-wal", "-shm"):
            side_path = Path(str(self.db) + side)
            if side_path.exists():
                side_path.unlink()
        shutil.copyfile(other, self.db)
        tracker.comment("PROJ-1", "body", "bvh:2")
        self.assertEqual(calls["n"], 2)

    def test_a_store_whose_schema_version_is_not_this_one_is_refused(self):
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:1")
        self.conn.execute("UPDATE schema_meta SET value=? WHERE "
                          "key='schema_version'",
                          (str(state_schema.CONTROL_VERSION + 1),))
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            tracker.comment("PROJ-1", "body", "bvh:2")
        self.assertEqual(caught.exception.code, "lane_blocked")
        self.assertIn("schema_newer", str(caught.exception))

    def test_a_replaced_store_that_is_not_a_store_is_refused(self):
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:1")
        self.conn.close()
        self.db.write_bytes(b"not a database" * 40)
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            tracker.comment("PROJ-1", "body", "bvh:2")
        self.assertEqual(caught.exception.code, "lane_blocked")

    def count_work(self):
        """SQLite VM steps (one tick per 100) on every handle the gate opens.

        A wall clock measures the machine, not the code: it said 1.0-3.4 s for
        the same work on the same store, and this counts the work itself.
        """
        import incidents_store as incident_store
        counter = {"n": 0}
        watchers = []

        def watch(conn):
            conn.set_progress_handler(
                lambda: counter.__setitem__("n", counter["n"] + 1), 100)
            watchers.append(conn)

        real_open = incident_store.open_store
        real_read = gate_mod.OutboundGate._open_read

        def counted_open(*args, **kwargs):
            conn = real_open(*args, **kwargs)
            watch(conn)
            return conn

        def counted_read(self_, *args, **kwargs):
            conn = real_read(self_, *args, **kwargs)
            watch(conn)
            return conn

        incident_store.open_store = counted_open
        gate_mod.OutboundGate._open_read = counted_read

        def restore():
            incident_store.open_store = real_open
            gate_mod.OutboundGate._open_read = real_read
            for conn in watchers:
                try:
                    conn.set_progress_handler(None, 0)
                except Exception:
                    pass

        self.addCleanup(restore)
        return counter

    def test_the_work_of_a_write_does_not_follow_the_store_size(self):
        counter = self.count_work()
        small_gate = self.fresh_gate()
        small = small_gate.gated_tracker(RecordingTracker())
        counter["n"] = 0
        small.comment("PROJ-1", "body", "bvh:small")
        small_first = counter["n"]

        big_conn = self.big_store(40000)
        big_gate = gate_mod.OutboundGate(conn=big_conn, lane="s1/a",
                                         policy=FAIL_CLOSED)
        big = big_gate.gated_tracker(RecordingTracker())
        counter["n"] = 0
        big.comment("PROJ-1", "body", "bvh:big")
        big_first = counter["n"]
        counter["n"] = 0
        big.comment("PROJ-1", "body", "bvh:big2")
        big_second = counter["n"]

        self.assertGreater(small_first, 0, "the counter saw no work at all")
        self.assertLessEqual(
            big_first, small_first * 2 + 10,
            f"the first write on 40000 rows did {big_first} steps against "
            f"{small_first} on an empty one")
        self.assertLessEqual(
            big_second, big_first,
            f"a later write ({big_second}) costs more than the first "
            f"({big_first})")
        self.assertLessEqual(
            big_second, small_first,
            f"a later write on a big store ({big_second}) works harder than a "
            f"write on a small one ({small_first})")

    def test_no_fresh_handle_is_left_behind(self):
        if os.name != "nt":
            return
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = ctypes.c_void_p

        def handles():
            count = ctypes.c_ulong()
            kernel.GetProcessHandleCount(
                ctypes.c_void_p(kernel.GetCurrentProcess()),
                ctypes.byref(count))
            return count.value

        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:0")
        before = handles()
        for index in range(50):
            tracker.comment("PROJ-1", "body", f"bvh:{index}")
        self.assertLessEqual(handles() - before, 2)

        self.open_incident()
        refused_gate = self.fresh_gate()
        blocked = refused_gate.gated_tracker(RecordingTracker())
        before = handles()
        for index in range(50):
            with self.assertRaises(gate_mod.OutboundGateRefused):
                blocked.comment("PROJ-1", "body", f"bvh:{index}")
        self.assertLessEqual(handles() - before, 2)

    def test_every_handle_the_gate_opens_is_closed(self):
        class RecordingConnection:
            def __init__(self, handle):
                object.__setattr__(self, "_handle", handle)
                object.__setattr__(self, "closed", False)

            def __getattr__(self, name):
                return getattr(object.__getattribute__(self, "_handle"), name)

            def __setattr__(self, name, value):
                if name in ("_handle", "closed"):
                    object.__setattr__(self, name, value)
                else:
                    setattr(object.__getattribute__(self, "_handle"), name,
                            value)

            def close(self):
                object.__setattr__(self, "closed", True)
                object.__getattribute__(self, "_handle").close()

        class RecordingSQLite:
            def __init__(self, real):
                self._real = real
                self.opened = []

            def __getattr__(self, name):
                return getattr(object.__getattribute__(self, "_real"), name)

            def connect(self, *args, **kwargs):
                proxy = RecordingConnection(
                    object.__getattribute__(self, "_real").connect(*args,
                                                                   **kwargs))
                object.__getattribute__(self, "opened").append(proxy)
                return proxy

        shim = RecordingSQLite(gate_mod.sqlite3)
        gate_mod.sqlite3 = shim
        self.addCleanup(setattr, gate_mod, "sqlite3", shim._real)
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        for index in range(5):
            tracker.comment("PROJ-1", "body", f"bvh:{index}")
        self.open_incident()
        for index in range(5):
            with self.assertRaises(gate_mod.OutboundGateRefused):
                tracker.comment("PROJ-1", "body", f"bvh:blocked{index}")
        self.assertTrue(shim.opened)
        self.assertTrue(all(handle.closed for handle in shim.opened),
                        [handle.closed for handle in shim.opened])

    def test_an_error_in_the_fresh_read_refuses_the_write(self):
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:1")
        self.conn.execute("DROP TABLE incidents")
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            tracker.comment("PROJ-1", "body", "bvh:2")
        self.assertEqual(caught.exception.code, "lane_blocked")

    def test_an_error_in_the_policy_check_refuses_the_write(self):
        real = outbound_scan.scanner_for
        outbound_scan.scanner_for = lambda policy: (_ for _ in ()).throw(
            RuntimeError("the engine registry vanished"))
        self.addCleanup(setattr, outbound_scan, "scanner_for", real)
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("TrackerAdapter", "comment", kwargs_for("comment"))
        self.assertEqual(caught.exception.code, "policy_refused")
        self.assertNotIn("vanished", str(caught.exception) + caught.exception.reason)


class ScanBudgetTest(_WriteCase):
    """S3 and S4: the budget is the elapsed time, and a stuck scan holds the gate."""

    def test_a_scan_that_holds_the_interpreter_past_its_budget_is_refused(self):
        import re

        class GilHolding:
            def scan(self, op, target, body=None, policy=None):
                re.match(r"(a+)+$", "a" * 23 + "b")
                return outbound_scan.Verdict(True, "")

        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("CodeHost", "approve", kwargs_for("approve"),
                       scanner=GilHolding(), scan_timeout=0.05)
        self.assertEqual(caught.exception.code, "policy_refused")
        self.assertIn("scan_timeout", str(caught.exception))

    def test_a_timed_out_scan_holds_the_gate_until_it_ends(self):
        import threading

        class Slow:
            def scan(self, op, target, body=None, policy=None):
                time.sleep(2.0)
                return outbound_scan.Verdict(True, "")

        gate = self.gate(policy=FAIL_CLOSED, scanner=Slow(), scan_timeout=0.05)
        proxy = gate.gated_code_host(RecordingCodeHost())
        before = threading.active_count()
        for _ in range(5):
            with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                proxy.approve(7, "head", "bvh:1")
            self.assertEqual(caught.exception.code, "policy_refused")
        self.assertLessEqual(threading.active_count() - before, 1)

        deadline = time.time() + 5
        sent = False
        while time.time() < deadline:
            try:
                self.write("CodeHost", "approve", kwargs_for("approve"),
                           scanner=None)
                sent = True
                break
            except gate_mod.OutboundGateRefused:
                time.sleep(0.1)
        self.assertTrue(sent, "the gate never recovered after the scan ended")

    def test_a_budget_that_is_not_a_positive_number_is_refused(self):
        for value in (None, float("inf"), float("nan"), 0, -1, "5"):
            with self.subTest(value=value):
                with self.assertRaises((ValueError, TypeError)):
                    gate_mod.OutboundGate(conn=self.conn, lane="s1/a",
                                          policy=FAIL_CLOSED,
                                          scan_timeout=value)


class RefusalTextTest(_WriteCase):
    """S5: a refusal names the field, never its value, whatever the scanner says."""

    def test_no_refusal_carries_the_outbound_text(self):
        secret = synthetic("aws")

        class Quotes:
            def scan(self, op, target, body=None, policy=None):
                if secret in str(body):
                    return outbound_scan.Verdict(False, "hit: " + str(body))
                return outbound_scan.scan(op, target, body=body, policy=policy)

        for scanner in (None, Quotes()):
            with self.subTest(scanner=scanner is not None):
                kwargs = kwargs_for("open_pr")
                kwargs["base_ref"] = secret
                with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                    self.write("CodeHost", "open_pr", kwargs, scanner=scanner)
                exc = caught.exception
                for text in (str(exc), exc.reason, exc.target, repr(exc),
                             str(exc.args)):
                    self.assertNotIn(secret, text)
                self.assertIn("base_ref", exc.reason)

    def test_a_refusal_names_the_field_that_was_scanned(self):
        secret = synthetic("aws")
        kwargs = kwargs_for("post_check")
        kwargs["summary"] = secret
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.write("CodeHost", "post_check", kwargs)
        self.assertIn("summary", caught.exception.reason)
        self.assertNotIn(secret, caught.exception.reason)


class GatedContractTest(_Base):
    """The frozen contract suite, in `implemented` mode, on the gated adapters.

    The doubles are the repository's own (`core/tests/adapter_doubles.py`, test
    code); the gate is the implementation under test. A double's
    `contract_seed` is handed to the gate, as a consumer would. The lead's rule:
    an implementation passes only with **zero skips**, so a suite that skips a
    call (an undeclared seed) fails here.
    """

    def gated(self, double, kind):
        tmp = Path(tempfile.mkdtemp(prefix="bvh-gated-contract-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        conn = store.open_store(tmp / "control.db", create=True)
        self.addCleanup(self._close, conn)
        source = tmp / "incidents.json"
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": []}), encoding="utf-8")
        incidents_migrate.import_json(conn)
        contract_suite.seed(conn)
        gate = gate_mod.OutboundGate(conn=conn, lane="s1/a", policy=PERMISSIVE)
        inner = double()
        proxy = (gate.gated_code_host(inner) if kind == "CodeHost"
                 else gate.gated_tracker(inner))
        hook = getattr(inner, "contract_seed", None)
        if callable(hook):
            proxy.contract_seed = hook
        return proxy

    def run_leg(self, interface, double):
        def factory():
            return self.gated(double, interface)

        class Leg(unittest.TestCase):
            def runTest(this):
                contract_suite.check_interface(this, interface, impl=factory(),
                                               expect="implemented",
                                               factory=factory)

        result = unittest.TestResult()
        Leg().run(result)
        problems = [traceback.strip().splitlines()[-1]
                    for _test, traceback in result.failures + result.errors]
        self.assertEqual(problems, [], "\n".join(problems))
        self.assertEqual([reason for _test, reason in result.skipped], [],
                         "the suite skipped a call: an implementation passes "
                         "only with zero skips")
        self.assertEqual(result.testsRun, 1, "the leg did not run")

    def test_the_gated_code_host_meets_the_frozen_contract(self):
        self.run_leg("CodeHost", adapter_doubles.StrictCodeHost)

    def test_the_gated_tracker_adapter_meets_the_frozen_contract(self):
        self.run_leg("TrackerAdapter", adapter_doubles.StrictTracker)

    def test_the_busy_store_is_refused_with_the_interfaces_code(self):
        self.assertEqual(gate_mod.LOCK_HELD, ifc.LOCK_HELD)
        real_sqlite = gate_mod.sqlite3
        for failure in (sqlite3.OperationalError("database is locked"),
                        sqlite3.OperationalError("database table is busy")):
            with self.subTest(failure=str(failure)):
                class Boom:
                    def __getattr__(self, name):
                        return getattr(real_sqlite, name)

                    def connect(self, *args, **kwargs):
                        raise failure

                gate_mod.sqlite3 = Boom()
                try:
                    gate = gate_mod.OutboundGate(conn=self.conn, lane="s1/a",
                                                 policy=PERMISSIVE)
                    with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                        gate.gated_tracker(RecordingTracker()).comment(
                            "PROJ-1", "body", "bvh:1")
                finally:
                    gate_mod.sqlite3 = real_sqlite
                self.assertEqual(caught.exception.code, ifc.LOCK_HELD)


class FieldWriteThroughRemoteWriterTest(unittest.TestCase):
    """LED-4: the field write is a remote write, and a lost reply leaves one object.

    The write goes through `RemoteWriter` with kind `field_write`, and the gate in
    front of the adapter. The adapter lands the field and then loses its reply;
    the writer's lookup decides, so the store ends with one object found by its
    key rather than a retry that would write a second one.
    """

    def setUp(self):
        import test_remote_writes as p03
        p03.remote_writes._CALLS.clear()
        p03.remote_writes._LEFTOVERS.clear()
        self.p03 = p03
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-field-write-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = p03.Project(self.tmp)
        self.addCleanup(self.project.close)

    def test_a_field_write_lands_once_and_a_lost_reply_settles_by_its_key(self):
        p03 = self.p03
        remote_writes = p03.remote_writes

        class LostReply(p03.Remote):
            """Lands the field, then the reply is lost."""

            def set_field(self, key, field, value, expected_version,
                          intent_key):
                objects = self._load()
                objects["F-1"] = {"remote_id": "F-1", "key": intent_key,
                                  "ticket": key, "field": field,
                                  "body": value, "kind": "field"}
                self._save(objects)
                raise RuntimeError("the reply was lost")

        remote = LostReply(self.project.remote_path, kind="field")
        gated = self.project.gate.gated_tracker(remote)

        def call(watched, intent_key):
            return watched.set_field("PROJ-1", "assignment", "permit-9", "0",
                                     intent_key)

        outcome = self.project.writer.send(
            gated, call, kind="field_write", target="PROJ-1", body="permit-9",
            key="bvh:field-1", expected_version="0",
            key_placement="field:assignment")
        self.assertEqual(outcome.intent.state, "CONFIRMED", outcome.why)
        self.assertEqual(outcome.result.outcome, "LANDED", outcome.why)
        self.assertEqual(list(remote.objects()), ["F-1"],
                         "a lost reply made a second object")
        self.assertEqual(remote.lookup_by_key("bvh:field-1").kind, "field")


class WatchedStoreTest(_WriteCase):
    """SF1: SQLite's own schema cookie, read with the incident check.

    Another process can drop the guards or the table in the WAL, where the main
    file's identity does not move until a checkpoint; the recorded
    `schema_version` in `schema_meta` does not move either. The gate reads
    SQLite's `PRAGMA schema_version` in the same fresh read as the incidents, so
    a store whose schema changed under it is verified in full again and refused.
    """

    CHILD = r"""
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA recursive_triggers=ON")
for statement in sys.argv[2].split(";;"):
    conn.execute(statement)
conn.close()
"""

    def ddl_elsewhere(self, path, statements):
        run = subprocess.run(
            [sys.executable, "-B", "-c", self.CHILD, str(path),
             ";;".join(statements)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)

    def db_for(self, label, blocked=True):
        directory = self.tmp / ("wal-" + label.replace(" ", "-"))
        directory.mkdir(parents=True, exist_ok=True)
        db = directory / "control.db"
        conn = store.open_store(db, create=True)
        self.addCleanup(self._close, conn)
        source = directory / "incidents.json"
        source.write_text(json.dumps({"schema": "bvh.incidents/v1",
                                      "incidents": []}), encoding="utf-8")
        incidents_migrate.import_json(conn)
        if blocked:
            conn.execute("INSERT INTO incidents(id, lane, target, rules, "
                         "status, opened_at) VALUES('INC-1', 's1/a', 't', '[]', "
                         "'open', 't')")
        return db, conn

    def refused_after(self, label, statements, blocked=True):
        db, conn = self.db_for(label, blocked=blocked)
        gate = gate_mod.OutboundGate(conn=conn, lane="s1/a", policy=FAIL_CLOSED)
        tracker = gate.gated_tracker(RecordingTracker())
        if blocked:
            with self.assertRaises(gate_mod.OutboundGateRefused) as first:
                tracker.comment("PROJ-1", "body", "bvh:1")
            self.assertEqual(first.exception.code, "lane_blocked")
        else:
            tracker.comment("PROJ-1", "body", "bvh:1")   # verified, and sent
        self.ddl_elsewhere(db, statements)
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            tracker.comment("PROJ-1", "body", "bvh:2")
        self.assertEqual(caught.exception.code, "lane_blocked",
                         str(caught.exception))
        return caught.exception

    def incident_triggers(self, conn):
        return [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='incidents'")]

    def test_guards_dropped_and_the_row_deleted_is_refused(self):
        triggers = self.incident_triggers(self.conn)
        self.assertTrue(triggers)
        exc = self.refused_after("guards", [f"DROP TRIGGER {name}"
                                            for name in triggers]
                                 + ["DELETE FROM incidents"])
        self.assertIn("schema", str(exc).lower())

    def test_a_table_dropped_is_refused(self):
        self.refused_after("table", ["PRAGMA foreign_keys=OFF",
                                     "DROP TABLE incidents"])

    def test_a_table_dropped_and_re_made_empty_is_refused(self):
        self.refused_after("remade", [
            "PRAGMA foreign_keys=OFF",
            "CREATE TABLE i2 AS SELECT * FROM incidents WHERE 0",
            "DROP TABLE incidents",
            "ALTER TABLE i2 RENAME TO incidents"])

    def test_an_index_dropped_is_refused(self):
        self.refused_after("index",
                           ["DROP INDEX incidents_one_open_per_lane_target"],
                           blocked=False)

    def test_guards_dropped_is_refused(self):
        triggers = self.incident_triggers(self.conn)
        self.assertTrue(triggers)
        self.refused_after("triggers", [f"DROP TRIGGER {name}"
                                        for name in triggers], blocked=False)

    def test_another_table_dropped_is_refused(self):
        self.refused_after("other", ["PRAGMA foreign_keys=OFF",
                                     "DROP TABLE locks"], blocked=False)

    def test_an_ordinary_insert_does_not_verify_again(self):
        calls = self.count_full_opens()
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:1")
        self.assertEqual(calls["n"], 1)
        for index in range(20):
            self.conn.execute(
                "INSERT INTO incidents(id, lane, target, rules, status, "
                "opened_at) VALUES(?, ?, 't', '[]', 'open', 't')",
                (f"OTHER-{index}", f"other/{index}"))
            tracker.comment("PROJ-1", "body", f"bvh:{index + 2}")
        self.assertEqual(calls["n"], 1)


class SignatureTest(_WriteCase):
    """SF3: the parts of the signature a mutation can drop."""

    def test_a_changed_user_version_is_verified_again(self):
        calls = self.count_full_opens()
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:1")
        self.assertEqual(calls["n"], 1)
        self.conn.execute("PRAGMA user_version=7")
        tracker.comment("PROJ-1", "body", "bvh:2")
        self.assertEqual(calls["n"], 2)

    def test_a_touched_store_file_is_verified_again(self):
        calls = self.count_full_opens()
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        tracker.comment("PROJ-1", "body", "bvh:1")
        self.assertEqual(calls["n"], 1)
        info = os.stat(str(self.db))
        os.utime(str(self.db), ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
        tracker.comment("PROJ-1", "body", "bvh:2")
        self.assertEqual(calls["n"], 2)

    def test_an_error_in_the_store_locator_is_refused(self):
        class LocatorFails:
            def __init__(self, conn):
                object.__setattr__(self, "_conn", conn)

            def execute(self, sql, *args):
                if "database_list" in sql:
                    raise sqlite3.OperationalError("no locator")
                return object.__getattribute__(self, "_conn").execute(sql,
                                                                      *args)

            def __getattr__(self, name):
                return getattr(object.__getattribute__(self, "_conn"), name)

        gate = gate_mod.OutboundGate(conn=LocatorFails(self.conn),
                                     lane="s1/a", policy=FAIL_CLOSED)
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            gate.gated_tracker(RecordingTracker()).comment("PROJ-1", "body",
                                                           "bvh:1")
        self.assertEqual(caught.exception.code, "lane_blocked")


class ScanPileupTest(_WriteCase):
    """SF2: one running scan per process, and the gate stays closed until it ends."""

    def slow_scanner(self, event):
        class Slow:
            def scan(self, op, target, body=None, policy=None):
                event.wait(10)
                return outbound_scan.Verdict(True, "")
        return Slow()

    def test_ten_gates_leave_one_hung_scan(self):
        import threading
        event = threading.Event()
        scanner = self.slow_scanner(event)
        before = threading.active_count()
        for _ in range(10):
            gate = gate_mod.OutboundGate(conn=self.conn, lane="s1/a",
                                         policy=FAIL_CLOSED, scanner=scanner,
                                         scan_timeout=0.05)
            with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                gate.gated_tracker(RecordingTracker()).comment(
                    "PROJ-1", "body", "bvh:1")
            self.assertEqual(caught.exception.code, "policy_refused")
            self.assertIn("scan_timeout", str(caught.exception))
        self.assertLessEqual(threading.active_count() - before, 1)
        event.set()
        self._wait_for_scan_slot()

    def test_ten_threads_on_one_gate_leave_one_hung_scan(self):
        import threading
        event = threading.Event()
        gate = gate_mod.OutboundGate(conn=self.conn, lane="s1/a",
                                     policy=FAIL_CLOSED,
                                     scanner=self.slow_scanner(event),
                                     scan_timeout=0.1)
        proxy = gate.gated_tracker(RecordingTracker())
        before = threading.active_count()
        results = []

        def run():
            try:
                proxy.comment("PROJ-1", "body", "bvh:1")
                results.append("sent")
            except gate_mod.OutboundGateRefused as exc:
                results.append(exc.code)

        threads = [threading.Thread(target=run) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(results.count("sent"), 0, results)
        self.assertLessEqual(threading.active_count() - before, 2)
        event.set()
        self._wait_for_scan_slot()

    def test_a_second_gate_waits_for_the_running_scan_then_proceeds(self):
        import threading
        event = threading.Event()
        stuck_gate = gate_mod.OutboundGate(conn=self.conn, lane="s1/a",
                                           policy=FAIL_CLOSED,
                                           scanner=self.slow_scanner(event),
                                           scan_timeout=0.05)
        with self.assertRaises(gate_mod.OutboundGateRefused):
            stuck_gate.gated_tracker(RecordingTracker()).comment(
                "PROJ-1", "body", "bvh:1")
        healthy = self.fresh_gate(scan_timeout=0.05)
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            healthy.gated_tracker(RecordingTracker()).comment(
                "PROJ-1", "body", "bvh:2")
        self.assertIn("scan_timeout", str(caught.exception))
        event.set()
        deadline = time.time() + 5
        sent = False
        while time.time() < deadline:
            try:
                healthy.gated_tracker(RecordingTracker()).comment(
                    "PROJ-1", "body", "bvh:3")
                sent = True
                break
            except gate_mod.OutboundGateRefused:
                time.sleep(0.05)
        self.assertTrue(sent, "the gate never recovered after the scan ended")



class SnapshotTest(_WriteCase):
    """R04: the signature and the incidents are one read transaction."""

    def test_a_close_during_the_signature_read_is_not_seen_by_this_check(self):
        self.open_incident()
        gate = self.fresh_gate()
        tracker = gate.gated_tracker(RecordingTracker())
        with self.assertRaises(gate_mod.OutboundGateRefused) as first:
            tracker.comment("PROJ-1", "body", "bvh:1")
        self.assertEqual(first.exception.code, "lane_blocked")

        db = self.db
        real = gate_mod.OutboundGate._cheap_signature

        def close_after(signature_self, path, conn):
            signature = real(signature_self, path, conn)
            other = store.open_store(db)
            other.execute(
                "UPDATE incidents SET status='closed', "
                "closed_at='2026-12-22T00:00:00', close_record='INC-1 closed', "
                "close_source_id='C-1' WHERE id='INC-1'")
            other.close()
            return signature

        gate_mod.OutboundGate._cheap_signature = close_after
        try:
            with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                tracker.comment("PROJ-1", "body", "bvh:2")
        finally:
            gate_mod.OutboundGate._cheap_signature = real
        self.assertEqual(caught.exception.code, "lane_blocked")



class StartFailureTest(_WriteCase):
    """A scan whose thread cannot start must not leave the process lock held."""

    def test_a_failed_thread_start_releases_the_scan_lock(self):
        import threading
        real = threading.Thread.start
        calls = {"n": 0}

        def failing_start(self_thread):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("cannot start the scan thread")
            return real(self_thread)

        threading.Thread.start = failing_start
        try:
            with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
                self.write("TrackerAdapter", "comment", kwargs_for("comment"))
        finally:
            threading.Thread.start = real
        self.assertEqual(caught.exception.code, "policy_refused")
        self.assertIn("scanner_error", str(caught.exception))
        # the lock is free again: the next write runs its scan and is sent
        _, inner = self.write("TrackerAdapter", "comment",
                              kwargs_for("comment"))
        self.assertEqual(len(inner.calls), 1)


class VerifyRaceTest(_WriteCase):
    """A store that changes while it is verified is verified again."""

    def test_a_signature_that_moved_during_the_verification_is_verified_again(self):
        calls = self.count_full_opens()
        real = gate_mod.OutboundGate._cheap_signature
        moved = {"n": 0}

        def shifting(signature_self, path, conn):
            signature = real(signature_self, path, conn)
            if isinstance(signature, tuple) and len(signature) == 4:
                moved["n"] += 1
                if moved["n"] == 2:      # the read taken from the verified conn
                    return signature[:2] + (signature[2] + 1,) + signature[3:]
            return signature

        gate_mod.OutboundGate._cheap_signature = shifting
        try:
            self.write("TrackerAdapter", "comment", kwargs_for("comment"))
        finally:
            gate_mod.OutboundGate._cheap_signature = real
        self.assertEqual(calls["n"], 2)



if __name__ == "__main__":
    unittest.main()
