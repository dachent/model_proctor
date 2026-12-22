#!/usr/bin/env python3
"""The contract suite must be passable, and must fail the fakes it exists for.

A contract test that every implementation passes is decoration. This suite
shows both directions:

  * a small in-memory implementation ("bench") of each interface passes in
    `implemented` mode — so the contract is satisfiable, not impossible;
  * deliberately wrong implementations (permissive, empty, wrong code,
    half-wired, missing method, wrong return type, a release that does not
    release) each fail, so the suite has teeth;
  * every stub refuses every call in `stub` mode, and a stub is a failure in
    `implemented` mode: a half-wired implementation cannot pass by refusing;
  * every documented refusal of every method has a case or a scenario, so a
    code a caller can meet is a code a test can show.

Run: python -m unittest discover -s core/tests -v
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite as suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402

CHECK_TRANSITIONS = ("success", "failure", "pending")


# ---------------------------------------------------------------------------
# A bench implementation: in memory, no store, and only as much behaviour as
# the contract names. It exists to show the suite can be passed.
# ---------------------------------------------------------------------------

class BenchStateService:
    def __init__(self):
        self.seen = set()

    def submit(self, request):
        if request.register_revision < 0:
            raise ifc.InterfaceRefused("StateService", "submit", ifc.STALE_REVISION)
        if not request.verb:
            raise ifc.InterfaceRefused("StateService", "submit", ifc.REQUEST_INVALID)
        try:
            json.dumps(request.payload)
        except (TypeError, ValueError) as exc:
            raise ifc.InterfaceRefused("StateService", "submit",
                                       ifc.SPOOL_UNREADABLE,
                                       f"the request cannot be written: {exc}") from None
        if request.request_id in self.seen:
            raise ifc.InterfaceRefused("StateService", "submit",
                                       ifc.REQUEST_ID_REUSED)
        self.seen.add(request.request_id)
        return ifc.StateAnswer(request.request_id, True,
                               answered_at="2026-12-21T00:00:00",
                               register_revision=request.register_revision)

    def snapshot(self):
        return ifc.Snapshot(1, "2026-12-21T00:00:00", {}, False)


class BenchLeaseStore:
    def __init__(self):
        self.rows = {}
        self.slots = {}

    def _group(self, kind, scope):
        return ("run" if kind in ("suite", "ab") else kind, scope.lower())

    def acquire(self, kind, scope, owner_id, processes=(), ttl_seconds=0,
                tmp_dir=None):
        if kind not in schema.LEASE_KINDS or not scope:
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.LEASE_INVALID)
        if not owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.ARGUMENT_MISSING)
        group = self._group(kind, scope)
        for row in self.rows.values():
            if row.state in ("held", "expired") and self._group(row.kind, row.scope) == group:
                raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.LEASE_HELD)
        lease = ifc.Lease(f"L-{len(self.rows) + 1}", kind, scope, owner_id,
                          tuple(processes), tmp_dir, "2026-12-21T00:00:00",
                          "2026-12-21T00:00:00" if ttl_seconds <= 0
                          else "2026-12-21T02:00:00")
        self.rows[lease.lease_id] = lease
        return lease

    def add_process(self, lease_id, process, role=None):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "add_process",
                                       ifc.ARGUMENT_MISSING)
        row = self.rows.get(lease_id)
        if row is None or row.state != "held":
            raise ifc.InterfaceRefused("LeaseStore", "add_process",
                                       ifc.LEASE_NOT_HELD)
        updated = ifc.Lease(row.lease_id, row.kind, row.scope, row.owner_id,
                            tuple(row.processes) + (process,), row.tmp_dir,
                            row.granted_at, row.ends_at)
        self.rows[lease_id] = updated
        return updated

    def release(self, lease_id, owner_id, reason=None):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "release", ifc.ARGUMENT_MISSING)
        row = self.rows.get(lease_id)
        if row is None or row.owner_id != owner_id or row.state != "held":
            raise ifc.InterfaceRefused("LeaseStore", "release", ifc.LEASE_NOT_HELD)
        released = ifc.Lease(row.lease_id, row.kind, row.scope, row.owner_id,
                             row.processes, row.tmp_dir, row.granted_at,
                             row.ends_at, "released", owner_id, reason)
        self.rows[lease_id] = released
        return released

    def release_overdue(self, lease_id, lead_id, reason, process_list):
        if not lease_id or not lead_id or not reason:
            raise ifc.InterfaceRefused("LeaseStore", "release_overdue",
                                       ifc.ARGUMENT_MISSING)
        row = self.rows.get(lease_id)
        if row is None:
            raise ifc.InterfaceRefused("LeaseStore", "release_overdue",
                                       ifc.LEASE_NOT_HELD)
        released = ifc.Lease(row.lease_id, row.kind, row.scope, row.owner_id,
                             tuple(process_list), row.tmp_dir, row.granted_at,
                             row.ends_at, "released", lead_id, reason)
        self.rows[lease_id] = released
        return released

    def held(self, scope=None):
        return [row for row in self.rows.values()
                if row.state in ("held", "expired")
                and (scope is None or row.scope == scope)]

    def reclaim(self, lease_id, live):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "reclaim", ifc.ARGUMENT_MISSING)
        row = self.rows.get(lease_id)
        if row is None:
            raise ifc.InterfaceRefused("LeaseStore", "reclaim", ifc.LEASE_NOT_HELD)
        for process in live or ():
            if not process.readable:
                raise ifc.InterfaceRefused("LeaseStore", "reclaim",
                                           ifc.LEASE_CHILD_UNREADABLE,
                                           f"pid {process.pid}")
        if live:
            raise ifc.InterfaceRefused("LeaseStore", "reclaim",
                                       ifc.LEASE_CHILD_ALIVE)
        reclaimed = ifc.Lease(row.lease_id, row.kind, row.scope, row.owner_id,
                              row.processes, row.tmp_dir, row.granted_at,
                              row.ends_at, "reclaimed")
        self.rows[lease_id] = reclaimed
        return reclaimed

    def acquire_remote_write(self, repo, owner_id, processes=(), ttl_seconds=0):
        if not repo or not owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire_remote_write",
                                       ifc.LEASE_INVALID if not repo
                                       else ifc.ARGUMENT_MISSING)
        return self.acquire("remote_write", repo, owner_id, processes, ttl_seconds)

    def acquire_slot(self, lane, session_id, agent, ttl_seconds):
        if not lane or not session_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire_slot",
                                       ifc.ARGUMENT_MISSING)
        if session_id in self.slots:
            raise ifc.InterfaceRefused("LeaseStore", "acquire_slot", ifc.LEASE_HELD)
        slot = ifc.SlotLease(f"S-{len(self.slots) + 1}", lane, session_id, agent,
                             "2026-12-21T00:00:00", None)
        self.slots[session_id] = slot
        return slot


class BenchReceiptStore:
    def __init__(self):
        self.rows = {}

    def issue(self, receipt):
        for name in ifc.Receipt.EVIDENCE_FIELDS:
            if not getattr(receipt, name, ""):
                raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                           ifc.RECEIPT_INCOMPLETE, name)
        if receipt.origin == "spool":
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                       ifc.RECEIPT_SPOOL_SUPPLIED)
        if receipt.origin not in schema.RECEIPT_ORIGINS:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                       ifc.RECEIPT_ORIGIN_UNKNOWN, receipt.origin)
        if receipt.tree_hash != receipt.observed_tree_hash:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                       ifc.RECEIPT_TREE_MISMATCH)
        self.rows[receipt.receipt_id] = receipt
        return receipt

    def read(self, receipt_id):
        if not receipt_id:
            raise ifc.InterfaceRefused("ReceiptStore", "read", ifc.ARGUMENT_MISSING)
        if receipt_id not in self.rows:
            raise ifc.InterfaceRefused("ReceiptStore", "read", ifc.RECEIPT_INCOMPLETE)
        return self.rows[receipt_id]

    def validate(self, receipt_id, tree_hash):
        if not receipt_id or not tree_hash:
            raise ifc.InterfaceRefused("ReceiptStore", "validate",
                                       ifc.ARGUMENT_MISSING)
        receipt = self.read(receipt_id)
        if receipt.tree_hash != tree_hash:
            raise ifc.InterfaceRefused("ReceiptStore", "validate",
                                       ifc.RECEIPT_TREE_MISMATCH)
        return receipt


class BenchAuthorityRegister:
    def __init__(self):
        self.holds = {}
        self.live_grants = {}
        self.rulings = {}
        self.relays = {}
        self.definitional = {}
        self.measurements = {}

    def revision(self):
        return 1

    def record_ruling(self, ruling):
        if not ruling.ruling_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_ruling",
                                       ifc.ARGUMENT_MISSING)
        self.rulings[ruling.ruling_id] = ruling
        return ruling

    def record_grant(self, grant):
        if not grant.grant_id or not grant.scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                       ifc.ARGUMENT_MISSING)
        if grant.source_kind == "relay" and grant.state == "active":
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                       ifc.GRANT_RELAY_ACTIVE)
        self.live_grants[grant.grant_id] = grant
        return grant

    def record_relay(self, relay):
        if not relay.relay_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_relay",
                                       ifc.ARGUMENT_MISSING)
        self.relays[relay.relay_id] = relay
        return relay

    def grants(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "grants",
                                       ifc.ARGUMENT_MISSING)
        return [grant for grant in self.live_grants.values()
                if grant.scope == scope and grant.state == "active"]
    def require_grant(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.ARGUMENT_MISSING)
        found = self.grants(scope)
        if not found:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.GRANT_MISSING)
        grant = found[0]
        if grant.consumed_at:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.GRANT_CONSUMED)
        now = at or "2026-12-21T00:00:00"
        if grant.expires_at and grant.expires_at <= now:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.GRANT_EXPIRED)
        return grant

    def consume_grant(self, grant_id, action_id, event_id):
        if not grant_id or not action_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                       ifc.ARGUMENT_MISSING)
        grant = self.live_grants.get(grant_id)
        if grant is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                       ifc.GRANT_MISSING)
        if grant.consumed_at:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                       ifc.GRANT_CONSUMED)
        consumed = ifc.Grant(grant.grant_id, grant.scope, grant.state,
                             grant.source_id, grant.source_kind, grant.expires_at,
                             grant.relay_session, grant.relay_seq,
                             grant.manifest_id, "2026-12-21T00:00:00", action_id)
        self.live_grants[grant_id] = consumed
        return consumed

    def place_hold(self, scope, reason, source_id, predicates):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "place_hold",
                                       ifc.ARGUMENT_MISSING)
        if not predicates:
            raise ifc.InterfaceRefused("AuthorityRegister", "place_hold",
                                       ifc.HOLD_PREDICATE_REQUIRED)
        for predicate in predicates:
            if predicate.predicate_type not in schema.PREDICATE_TYPES:
                raise ifc.InterfaceRefused("AuthorityRegister", "place_hold",
                                           ifc.PREDICATE_EXPRESSION,
                                           predicate.predicate_type)
        hold = ifc.Hold(f"H-{len(self.holds) + 1}", scope, reason, source_id,
                        "held", tuple(predicates))
        self.holds[hold.hold_id] = hold
        return hold

    def evaluate_hold(self, hold_id, facts):
        hold = self.holds.get(hold_id)
        if hold is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "evaluate_hold",
                                       ifc.ARGUMENT_MISSING)
        for predicate in hold.predicates:
            if predicate.predicate_type == "ticket_status":
                actual = (facts.get("ticket_status") or {}).get(predicate.ticket_key)
                if actual != predicate.ticket_state:
                    return hold
            elif predicate.predicate_type == "pr_merged":
                merged = ((facts.get("pr_merged") or {}).get(predicate.repo)
                          or {}).get(predicate.pr_number)
                if merged is not True:
                    return hold
            elif predicate.predicate_type == "at_green":
                if not (facts.get("at_green") or {}).get(predicate.at_id):
                    return hold
            elif predicate.predicate_type == "ruling_present":
                if not (facts.get("ruling_present") or {}).get(predicate.ruling_id):
                    return hold
            elif predicate.predicate_type == "time":
                if not facts.get("now") or facts["now"] < predicate.due_at:
                    return hold
        return ifc.Hold(hold.hold_id, hold.scope, hold.reason, hold.source_id,
                        "released", hold.predicates, "2026-12-21T00:00:00", "met")

    def record_definitional(self, ruling):
        if not ruling.ruling_id or not ruling.question:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_definitional",
                                       ifc.ARGUMENT_MISSING)
        registered = (ruling.measurement_script
                      and ruling.measurement_script_sha256
                      and ruling.measurement_script_commit)
        if not ruling.candidates or not registered:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_definitional",
                                       ifc.MEASUREMENT_UNREGISTERED)
        self.definitional[ruling.ruling_id] = ruling
        return ruling

    def record_measurement(self, measurement):
        if not measurement.measurement_id or not measurement.definitional_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.ARGUMENT_MISSING)
        if measurement.ended_at is None or measurement.refused_reason:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.MEASUREMENT_REFUSED,
                                       measurement.refused_reason or "never ended")
        if measurement.discriminating is False:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.MEASUREMENT_NOT_DISCRIMINATING)
        self.measurements[measurement.measurement_id] = measurement
        return measurement

    def decide_definitional(self, ruling_id, candidate, source_id):
        if not candidate or not source_id:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                       "decide_definitional",
                                       ifc.ARGUMENT_MISSING)
        ruling = self.definitional.get(ruling_id)
        if ruling is None:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                       "decide_definitional",
                                       ifc.ARGUMENT_MISSING)
        raise ifc.InterfaceRefused("AuthorityRegister", "decide_definitional",
                                   ifc.ADJUDICATION_OPEN, "the condition is unmet")


class BenchLedger:
    def __init__(self):
        self.rows = {}
        self.by_entity = {}

    def append(self, event, expected_revision):
        if not event.event_id or not event.entity_id:
            raise ifc.InterfaceRefused("Ledger", "append", ifc.ARGUMENT_MISSING)
        if event.event_id in self.rows:
            raise ifc.InterfaceRefused("Ledger", "append", ifc.DUPLICATE_EVENT)
        key = (event.entity_type, event.entity_id)
        current = self.by_entity.get(key, 0)
        if expected_revision != current:
            raise ifc.InterfaceRefused("Ledger", "append", ifc.STALE_REVISION,
                                       f"expected {expected_revision}, current {current}")
        if event.state_from and event.state_to:
            try:
                schema.check_transition("ticket", event.state_from, event.state_to)
            except schema.StateRefused as exc:
                raise ifc.InterfaceRefused("Ledger", "append",
                                           ifc.ILLEGAL_TRANSITION,
                                           str(exc)) from None
        self.rows[event.event_id] = event
        self.by_entity[key] = (event.revision_after if event.revision_after
                               is not None else current + 1)
        return event

    def events_for(self, entity_type, entity_id):
        return [event for event in self.rows.values()
                if event.entity_type == entity_type and event.entity_id == entity_id]

    def events(self, entity_type, entity_id):
        if not entity_type or not entity_id:
            raise ifc.InterfaceRefused("Ledger", "events", ifc.ARGUMENT_MISSING)
        return self.events_for(entity_type, entity_id)


class BenchTracker:
    def __init__(self):
        self.tickets = {"PROJ-1": ifc.TicketView("PROJ-1", "CODING", 2,
                                                 title="a ticket",
                                                 body="the body")}
        self.comments = {}
        self.plans = {"PROJ-1": ifc.PlanView("comment:1", "d", "v1")}

    def read_ticket(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ARGUMENT_MISSING)
        if key not in self.tickets:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN, key)
        return self.tickets[key]

    def list_ready(self, query):
        if not query.get("keys"):
            raise ifc.InterfaceRefused("TrackerAdapter", "list_ready",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no selection in the query")
        return []

    def comment(self, key, body, intent_key):
        if not key or not body:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.INTENT_KEY_REQUIRED)
        return ifc.Delivery("written", key=intent_key, remote_id="c-1",
                            read_back=body)

    def transition(self, key, state, source_id, intent_key):
        if not key or not source_id:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ARGUMENT_MISSING)
        if state not in schema.TICKET_STATES:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ILLEGAL_TRANSITION, state)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.INTENT_KEY_REQUIRED)
        return ifc.Delivery("written", key=intent_key)

    def lookup_by_key(self, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                   ifc.KEY_LOOKUP_MISSING, intent_key)

    def read_comments(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                       ifc.ARGUMENT_MISSING)
        return list(self.comments.get(key, []))

    def publish_plan(self, key, plan, expected_version, intent_key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.INTENT_KEY_REQUIRED)
        self.plans[key] = plan
        return ifc.Delivery("read_back", key=intent_key, read_back=plan.digest)

    def read_plan(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ARGUMENT_MISSING)
        if key not in self.plans:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ADAPTER_UNKNOWN, key)
        return self.plans[key]

    def validate_delivery(self, key, expected):
        if not key or expected is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        return expected


class BenchCodeHost:
    def __init__(self):
        self.refs = {"main": "0" * 40, "integration/s1": "1" * 40}
        self.prs = {}

    def read_head(self, ref):
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "read_head",
                                       ifc.ARGUMENT_MISSING)
        if ref not in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "read_head",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return self.refs[ref]

    def tree_of(self, rev):
        if not rev:
            raise ifc.InterfaceRefused("CodeHost", "tree_of", ifc.ARGUMENT_MISSING)
        if rev not in self.refs and rev not in ("rev", "rev-1", "head", "sha"):
            raise ifc.InterfaceRefused("CodeHost", "tree_of", ifc.ADAPTER_UNKNOWN)
        return f"tree-{rev[:8]}"

    def read_blob(self, rev, path):
        if not path:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ARGUMENT_MISSING)
        if rev not in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "read_blob", ifc.ADAPTER_UNKNOWN)
        return b"body"

    def compare(self, base_ref, head_ref):
        if not base_ref or not head_ref:
            raise ifc.InterfaceRefused("CodeHost", "compare", ifc.ARGUMENT_MISSING)
        return ifc.Compare(base_ref, head_ref, True)

    def create_branch(self, name, rev, intent_key):
        if not name:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.INTENT_KEY_REQUIRED)
        if name in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "create_branch",
                                       ifc.BRANCH_EXISTS, name)
        self.refs[name] = rev
        return ifc.RefWrite(name, rev, True, intent_key)

    def update_branch(self, name, rev, expected_sha, intent_key):
        if not name or not expected_sha:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.INTENT_KEY_REQUIRED)
        if name not in self.refs:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.BRANCH_MISSING, name)
        if self.refs[name] != expected_sha:
            raise ifc.InterfaceRefused("CodeHost", "update_branch",
                                       ifc.HEAD_MOVED, self.refs[name])
        self.refs[name] = rev
        return ifc.RefWrite(name, rev, False, intent_key)

    def open_pr(self, head_ref, base_ref, title, body, intent_key):
        if not head_ref or not base_ref or not title:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "open_pr",
                                       ifc.INTENT_KEY_REQUIRED)
        number = len(self.prs) + 1
        view = ifc.PrView("example/repo", number, head_ref,
                          self.refs.get(head_ref, "head-sha"), base_ref,
                          self.refs.get(base_ref, "base-sha"), "author", "open",
                          True)
        self.prs[number] = view
        return number

    def pr_state(self, number):
        if not number:
            raise ifc.InterfaceRefused("CodeHost", "pr_state", ifc.ARGUMENT_MISSING)
        if number not in self.prs:
            raise ifc.InterfaceRefused("CodeHost", "pr_state", ifc.ADAPTER_UNKNOWN)
        return self.prs[number]

    def merge(self, number, expected_head, expected_base, message, intent_key):
        if not expected_head or not expected_base:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.INTENT_KEY_REQUIRED)
        view = self.pr_state(number)
        if view.base_sha != expected_base:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.BASE_MOVED,
                                       f"composed on {expected_base}, "
                                       f"found {view.base_sha}")
        if view.head_sha != expected_head:
            raise ifc.InterfaceRefused("CodeHost", "merge", ifc.HEAD_MOVED,
                                       f"expected {expected_head}, "
                                       f"found {view.head_sha}")
        self.refs[view.base_ref] = view.head_sha
        return view.head_sha

    def post_check(self, sha, name, state, summary, intent_key):
        if not sha or not name:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.ARGUMENT_MISSING)
        if state not in CHECK_TRANSITIONS:
            raise ifc.InterfaceRefused("CodeHost", "post_check", ifc.CHECK_REFUSED)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.INTENT_KEY_REQUIRED)
        return ifc.Delivery("written", key=intent_key, remote_id=f"check-{name}")

    def approve(self, number, expected_head, intent_key):
        if not number or not expected_head:
            raise ifc.InterfaceRefused("CodeHost", "approve", ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "approve",
                                       ifc.INTENT_KEY_REQUIRED)
        if number not in self.prs:
            raise ifc.InterfaceRefused("CodeHost", "approve", ifc.ADAPTER_UNKNOWN)
        return ifc.Delivery("written", key=intent_key, remote_id=f"approval-{number}")

    def revoke_approval(self, number, intent_key):
        if not number:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.INTENT_KEY_REQUIRED)
        if number not in self.prs:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ADAPTER_UNKNOWN)
        return ifc.Delivery("written", key=intent_key)

    def required_checks(self, ref):
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "required_checks",
                                       ifc.ARGUMENT_MISSING)
        return ["pinned-check", "suites"]

    def runs_for_commit(self, repo, sha):
        if not repo or not sha:
            raise ifc.InterfaceRefused("CodeHost", "runs_for_commit",
                                       ifc.ARGUMENT_MISSING)
        return []

    def read_run(self, run_id):
        if not run_id:
            raise ifc.InterfaceRefused("CodeHost", "read_run",
                                       ifc.ARGUMENT_MISSING)
        raise ifc.InterfaceRefused("CodeHost", "read_run", ifc.ADAPTER_UNKNOWN,
                                   run_id)

    def validate_delivery(self, repo, number, expected):
        if not repo or not number or expected is None:
            raise ifc.InterfaceRefused("CodeHost", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        return expected


BENCH = {
    "StateService": BenchStateService,
    "LeaseStore": BenchLeaseStore,
    "ReceiptStore": BenchReceiptStore,
    "AuthorityRegister": BenchAuthorityRegister,
    "Ledger": BenchLedger,
    "TrackerAdapter": BenchTracker,
    "CodeHost": BenchCodeHost,
}


class _Inner(unittest.TestCase):
    """An inner test case so the suite's own assertions can be observed."""

    def runTest(self):
        pass


class BenchPassesTest(unittest.TestCase):
    def test_the_bench_implementation_passes_every_interface(self):
        for name, factory in BENCH.items():
            with self.subTest(interface=name):
                suite.check_interface(_Inner(), name, factory(), expect="implemented")


class StubModeTest(unittest.TestCase):
    def test_every_stub_refuses_in_stub_mode(self):
        suite.check_all_stubs(_Inner())

    def test_a_stub_fails_in_implemented_mode(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                with self.assertRaises(AssertionError):
                    suite.check_interface(_Inner(), name, ifc.stub(name),
                                          expect="implemented")


def permissive_fake(interface):
    """Every method returns None: the shape a lazy implementation has."""
    namespace = {}
    for method in ifc.INTERFACE_METHODS[interface]:
        def one(self, *args, **kwargs):
            return None
        namespace[method] = one
    return type(interface + "Permissive", (), namespace)()


def empty_fake(interface):
    """Every method answers with an empty container: worse, it looks valid."""
    namespace = {}
    for method in ifc.INTERFACE_METHODS[interface]:
        def one(self, *args, **kwargs):
            return []
        namespace[method] = one
    return type(interface + "Empty", (), namespace)()


def wrong_code_fake(interface):
    namespace = {}
    for method in ifc.INTERFACE_METHODS[interface]:
        def one(self, *args, _i=interface, _m=method, **kwargs):
            raise ifc.InterfaceRefused(_i, _m, ifc.ADAPTER_UNKNOWN)
        namespace[method] = one
    return type(interface + "WrongCode", (), namespace)()


def half_wired_fake(interface):
    namespace = {}
    for method in ifc.INTERFACE_METHODS[interface]:
        def one(self, *args, _i=interface, _m=method, **kwargs):
            raise ifc.NotImplementedRefusal(_i, _m, "P00")
        namespace[method] = one
    return type(interface + "HalfWired", (), namespace)()


def missing_method_fake(interface):
    namespace = {}
    for method in ifc.INTERFACE_METHODS[interface][1:]:
        def one(self, *args, _i=interface, _m=method, **kwargs):
            raise ifc.NotImplementedRefusal(_i, _m, "P00")
        namespace[method] = one
    return type(interface + "Missing", (), namespace)()


class FakesFailTest(unittest.TestCase):
    """The control for every check above: a wrong implementation must not pass."""

    def test_a_permissive_fake_fails_every_interface(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                with self.assertRaises(AssertionError):
                    suite.check_interface(_Inner(), name, permissive_fake(name))

    def test_an_empty_fake_fails(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                with self.assertRaises(AssertionError):
                    suite.check_interface(_Inner(), name, empty_fake(name))

    def test_a_wrong_refusal_code_fails(self):
        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "ReceiptStore",
                                  wrong_code_fake("ReceiptStore"))

    def test_a_half_wired_fake_fails_in_implemented_mode(self):
        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "AuthorityRegister",
                                  half_wired_fake("AuthorityRegister"))

    def test_a_missing_method_fails(self):
        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "CodeHost",
                                  missing_method_fake("CodeHost"))

    def test_a_wrong_return_type_fails(self):
        class NoneSnapshot(BenchStateService):
            def snapshot(self):
                return None

        class ListReceipts(BenchReceiptStore):
            def read(self, receipt_id):
                return []

        class IntGrants(BenchAuthorityRegister):
            def revision(self):
                return None

        for name, impl in (("StateService", NoneSnapshot()),
                           ("ReceiptStore", ListReceipts()),
                           ("AuthorityRegister", IntGrants())):
            with self.subTest(interface=name):
                with self.assertRaises(AssertionError):
                    suite.check_interface(_Inner(), name, impl)

    def test_an_answer_without_its_code_fails(self):
        class NoCode(BenchStateService):
            def submit(self, request):
                super().submit(request)
                return ifc.StateAnswer(request.request_id, False)

        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "StateService", NoCode())

    def test_a_release_that_does_not_release_fails(self):
        class StickyLease(BenchLeaseStore):
            """Says released, keeps holding: the scope never comes free."""

            def release(self, lease_id, owner_id, reason=None):
                row = self.rows[lease_id]
                return ifc.Lease(row.lease_id, row.kind, row.scope, row.owner_id,
                                 row.processes, row.tmp_dir, row.granted_at,
                                 row.ends_at, "held", owner_id, reason)

        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "LeaseStore", StickyLease())

    def test_a_permissive_definitional_register_fails(self):
        class Permissive(BenchAuthorityRegister):
            def record_definitional(self, ruling):
                return ruling

            def record_measurement(self, measurement):
                return measurement

        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "AuthorityRegister", Permissive())

    def test_a_tracker_write_without_its_key_fails(self):
        class NoKey(BenchTracker):
            def comment(self, key, body, intent_key):
                if not key or not body:
                    raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                               ifc.ARGUMENT_MISSING)
                return ifc.Delivery("written", key=None)

        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "TrackerAdapter", NoKey())

    def test_an_unknown_expectation_is_refused(self):
        with self.assertRaises(ValueError):
            suite.check_interface(_Inner(), "CodeHost", BENCH["CodeHost"](),
                                  expect="maybe")


class DocumentationDriftTest(unittest.TestCase):
    def test_no_documented_refusal_lacks_a_case(self):
        self.assertEqual(suite.documented_without_case(), [])

    def test_every_case_code_is_documented_for_its_call(self):
        self.assertEqual(suite.undocumented_cases(), [])

    def test_every_interface_has_cases(self):
        for name in ifc.STUBS:
            self.assertTrue([case for case in suite.CASES
                             if case.interface == name],
                            f"{name} has no documented invalid call")

    def test_every_interface_has_a_valid_call(self):
        for name in ifc.STUBS:
            self.assertTrue([call for call in suite.CALLS
                             if call.interface == name],
                            f"{name} has no typed call")

    def test_an_empty_result_is_declared_per_method(self):
        for pair in suite.EMPTY_OK:
            self.assertIn(pair[0], ifc.INTERFACE_METHODS)
            self.assertIn(pair[1], ifc.INTERFACE_METHODS[pair[0]])

    def test_the_tracker_and_code_host_contract_has_its_scenarios(self):
        """S-PLN owns the conformance suite and the fake (TRK-2)."""
        code_host = [s for s in suite.SCENARIOS if s.interface == "CodeHost"]
        self.assertTrue(code_host)
        self.assertEqual([s for s in suite.SCENARIOS
                          if s.interface == "TrackerAdapter"], [])


if __name__ == "__main__":
    unittest.main()
