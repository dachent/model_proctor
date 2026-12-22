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
import json
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite  # noqa: E402
import incidents_migrate  # noqa: E402
import incidents_store as store  # noqa: E402
import interfaces as ifc  # noqa: E402
import outbound_gate as gate_mod  # noqa: E402
import outbound_scan  # noqa: E402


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

    def runs_for_commit(self, repo, sha):
        self._record("runs_for_commit", (repo, sha))
        return []

    def read_run(self, run_id):
        self._record("read_run", (run_id,))
        return ifc.RunView(run_id=run_id, sha="sha", status="success")

    def validate_delivery(self, repo, number, expected):
        self._record("validate_delivery", (repo, number, expected))
        return expected


TRACKER_WRITES = ("comment", "transition", "publish_plan")
CODE_HOST_WRITES = ("create_branch", "update_branch", "open_pr", "merge",
                    "post_check", "approve", "revoke_approval")
CODE_HOST_READS = ("read_head", "tree_of", "read_blob", "compare", "pr_state",
                   "lookup_by_key", "list_prs", "read_pr_comments",
                   "required_checks", "runs_for_commit", "read_run",
                   "validate_delivery")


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

    def gate(self, policy=PERMISSIVE, lane="s1/a", conn=None, scanner=None):
        return gate_mod.OutboundGate(conn=conn if conn is not None else self.conn,
                                     lane=lane, policy=policy,
                                     scanner=scanner if scanner is not None
                                     else self.scanner)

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


class PolicyTest(_Base):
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
        self.refused("policy_refused", gate.gated_tracker(self.tracker).comment,
                     "PROJ-1", "body", "bvh:1")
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
        self.assertIn("scanner_error: RuntimeError", str(exc))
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

        gate = self.gate(policy=None,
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
                self.assertEqual(len(self.scanner.calls), 1)
                op, target, body = self.scanner.calls[0]
                self.assertEqual(op, "write")
                self.assertTrue(target.startswith("tracker:"), target)
                self.assertIn(secret, json.dumps(body))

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
        """Each write passes the scan once, and no write has a clean path round it."""
        for name in CODE_HOST_WRITES:
            with self.subTest(write=name):
                self.scanner = RecordingScanner()
                self.host = RecordingCodeHost()
                gate = self.gate(policy=FAIL_CLOSED)
                call = getattr(gate.gated_code_host(self.host), name)
                call(*self.code_host_calls(name, "a note"))
                self.assertEqual(len(self.scanner.calls), 1)
                op, target, body = self.scanner.calls[0]
                self.assertEqual(op, "write")
                self.assertTrue(target.startswith("codehost:"), target)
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
        body = json.dumps(self.scanner.calls[0][2])
        self.assertIn(secret, body)

    def test_every_read_is_not_scanned(self):
        self.scanner = RecordingScanner()
        gate = self.gate(policy=FAIL_CLOSED)
        tracker = gate.gated_tracker(self.tracker)
        tracker.read_ticket("PROJ-1")
        tracker.list_ready({"keys": ["PROJ-1"]})
        tracker.read_comments("PROJ-1")
        tracker.read_plan("PROJ-1")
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
        """One gated adapter on its own migrated store; the suite seeds itself."""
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
        return gate.gated_tracker(RecordingTracker())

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


if __name__ == "__main__":
    unittest.main()
