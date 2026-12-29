#!/usr/bin/env python3
"""The contract suite must be passable, and must fail the fakes it exists for.

A contract test that every implementation passes is decoration. This suite
shows both directions:

  * a small in-memory implementation ("bench") of each interface passes in
    `implemented` mode — so the contract is satisfiable, not impossible — and
    the bench itself is correct where the contract says so (it does not reclaim
    an unexpired lease, does not release a lease as overdue, does not store
    equal results as discriminating);
  * deliberately wrong implementations each fail, so the suite has teeth: an
    adapter that refuses every call, a merge that returns None, a service that
    accepts any revision, a register that hands out consumed grants or releases
    a hold on facts it was not given, a second remote-write or slot holder, an
    `add_process` that does nothing, a receipt store that fills missing evidence
    in silently;
  * every documented refusal of every method has a case or a scenario, so a code
    a caller can meet is a code a test can show;
  * each scenario runs on a fresh implementation, so one cannot pass on state
    another left behind.

Run: python -m unittest discover -s core/tests -v
"""
import dataclasses
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite as suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402

CHECK_STATES = ("success", "failure", "pending")


def _utc_shaped(text):
    """The one time shape (the suite does not parse dates, only the shape)."""
    import re
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", str(text)))
NOW = "2026-12-21T00:00:00"


# ---------------------------------------------------------------------------
# A bench implementation: in memory, no store, and only as much behaviour as
# the contract names. It exists to show the suite can be passed.
# ---------------------------------------------------------------------------

class BenchStateService:
    def __init__(self):
        self.seen = set()
        self.sids = {}
        self.current_revision = 1

    def submit(self, request):
        try:
            json.dumps(request.payload)
        except (TypeError, ValueError) as exc:
            raise ifc.InterfaceRefused("StateService", "submit",
                                       ifc.SPOOL_UNREADABLE,
                                       f"the request cannot be written: {exc}") from None
        if request.register_revision < 0:
            raise ifc.InterfaceRefused("StateService", "submit", ifc.STALE_REVISION)
        if not request.verb:
            raise ifc.InterfaceRefused("StateService", "submit", ifc.REQUEST_INVALID)
        if request.register_revision < self.current_revision:
            raise ifc.InterfaceRefused("StateService", "submit", ifc.STALE_REVISION,
                                       f"the register is at "
                                       f"{self.current_revision}")
        folded = request.sid.casefold()
        if folded in self.sids and self.sids[folded] != request.sid:
            raise ifc.InterfaceRefused("StateService", "submit",
                                       ifc.CASE_COLLISION,
                                       f"{request.sid!r} differs only in case "
                                       f"from {self.sids[folded]!r}")
        if request.request_id in self.seen:
            raise ifc.InterfaceRefused("StateService", "submit",
                                       ifc.REQUEST_ID_REUSED)
        self.sids[folded] = request.sid
        self.seen.add(request.request_id)
        return ifc.StateAnswer(request.request_id, True, answered_at=NOW,
                               register_revision=request.register_revision)

    def snapshot(self):
        return ifc.Snapshot(1, NOW, {}, False)


class BenchLeaseStore:
    """Leases with a fixed clock: `ends_at <= NOW` is expired."""

    def contract_seed(self):
        return {}

    def __init__(self):
        self.rows = {}
        self.slots = {}
        self.unsaved = "the-unsaved-folder"

    def _group(self, kind, scope):
        return ("run" if kind in ("suite", "ab") else kind, scope.lower())

    def _expired(self, lease):
        return lease.ends_at <= NOW

    def acquire(self, kind, scope, owner_id, processes=(), ttl_seconds=0,
                tmp_dir=None):
        if kind not in schema.LEASE_KINDS or not scope:
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.LEASE_INVALID)
        if not owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.ARGUMENT_MISSING)
        group = self._group(kind, scope)
        for row in self.rows.values():
            if row.state == "held" and self._group(row.kind, row.scope) == group:
                raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.LEASE_HELD)
        ends = NOW if ttl_seconds <= 0 else "2026-12-21T01:00:00"
        lease = ifc.Lease(f"L-{len(self.rows) + 1}", kind, scope, owner_id,
                          tuple(processes), tmp_dir, NOW, ends)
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
        if row is None or row.state != "held":
            raise ifc.InterfaceRefused("LeaseStore", "release_overdue",
                                       ifc.LEASE_NOT_HELD)
        if not self._expired(row):
            raise ifc.InterfaceRefused("LeaseStore", "release_overdue",
                                       ifc.LEASE_NOT_EXPIRED)
        released = ifc.Lease(row.lease_id, row.kind, row.scope, row.owner_id,
                             tuple(process_list), row.tmp_dir, row.granted_at,
                             row.ends_at, "released", lead_id, reason)
        self.rows[lease_id] = released
        return released

    def held(self, scope=None):
        return [row for row in self.rows.values()
                if row.state == "held" and (scope is None or row.scope == scope)]

    def reclaim(self, lease_id, live):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "reclaim", ifc.ARGUMENT_MISSING)
        row = self.rows.get(lease_id)
        if row is None or row.state != "held":
            raise ifc.InterfaceRefused("LeaseStore", "reclaim", ifc.LEASE_NOT_HELD)
        if not self._expired(row):
            raise ifc.InterfaceRefused("LeaseStore", "reclaim",
                                       ifc.LEASE_NOT_EXPIRED)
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

    def overdue(self, now=None, grace_seconds=60):
        when = now or NOW
        if isinstance(grace_seconds, bool) or not isinstance(
                grace_seconds, (int, float)) or grace_seconds < 0:
            raise ifc.InterfaceRefused("LeaseStore", "overdue",
                                       ifc.ARGUMENT_MISSING,
                                       f"grace {grace_seconds!r}")
        if not _utc_shaped(when):
            raise ifc.InterfaceRefused("LeaseStore", "overdue",
                                       ifc.LEASE_INVALID, when)
        pages = []
        for row in self.rows.values():
            if row.state != "held" or not _utc_shaped(row.ends_at):
                continue
            if row.ends_at <= when and row.ends_at != "2026-12-21T01:00:00":
                pages.append({"lease_id": row.lease_id, "kind": row.kind,
                              "scope": row.scope, "owner_id": row.owner_id,
                              "ends_at": row.ends_at,
                              "page": "lease_overdue",
                              "overdue_seconds": int(grace_seconds)})
        return pages

    def acquire_slot(self, lane, session_id, agent, ttl_seconds):
        if not lane or not session_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire_slot",
                                       ifc.ARGUMENT_MISSING)
        if session_id in self.slots and self.slots[session_id].state == "held":
            raise ifc.InterfaceRefused("LeaseStore", "acquire_slot", ifc.LEASE_HELD)
        slot = ifc.SlotLease(f"S-{len(self.slots) + 1}", lane, session_id, agent,
                             NOW, None)
        self.slots[session_id] = slot
        return slot

    def release_slot(self, slot_id, session_id):
        if not slot_id or not session_id:
            raise ifc.InterfaceRefused("LeaseStore", "release_slot",
                                       ifc.ARGUMENT_MISSING)
        for key, slot in self.slots.items():
            if slot.slot_id == slot_id and slot.session_id == session_id:
                released = ifc.SlotLease(slot.slot_id, slot.lane, slot.session_id,
                                         slot.agent, slot.taken_at, slot.ends_at,
                                         "released")
                self.slots[key] = released
                return released
        raise ifc.InterfaceRefused("LeaseStore", "release_slot",
                                   ifc.LEASE_NOT_HELD)

    def held_slots(self, lane=None):
        return [slot for slot in self.slots.values() if slot.state == "held"
                and (lane is None or slot.lane == lane)]


class BenchReceiptStore:
    def __init__(self):
        self.rows = {}
        # the seed's one event id that belongs to another entity (contract_suite.seed)
        self.used_event_ids = {suite.CLASH_EVENT}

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
        if receipt.terminal_status == "passed" and receipt.verified_tree != receipt.tree_hash:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                       ifc.RECEIPT_TREE_MISMATCH,
                                       "a passed receipt verifies its own tree")
        if receipt.receipt_id in self.rows:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                       ifc.RECEIPT_EXISTS, "the id is used")
        event_id = "receipt:%s" % receipt.receipt_id
        if event_id in self.used_event_ids:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                       ifc.DUPLICATE_EVENT,
                                       "the event id belongs to another entity")
        key = (receipt.ticket_key, receipt.acceptance_item, receipt.tree_hash)
        for row in self.rows.values():
            if (row.terminal_status == "passed"
                    and (row.ticket_key, row.acceptance_item, row.tree_hash) == key):
                raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                           ifc.RECEIPT_EXISTS,
                                           "one passed receipt per tree")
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
        self.holds_by_id = {}
        # the ids a store would already hold (contract_suite._take_event)
        self.taken_event_ids = set()
        self.live_grants = {}
        self.rulings = {}
        self.relays = {}
        self.definitional = {}
        self.measurements = {}
        # the rows every case may assume (contract_suite.seed, in memory)
        for ruling_id, met in (("D-1", "t"), ("D-2", None)):
            self.definitional[ruling_id] = ifc.DefinitionalRuling(
                ruling_id, "what does it mean", "the owner said", ("a", "b"),
                "when X lands", "OPEN", None, "scripts/measure.py", "abc",
                "0" * 40, met, "seeded" if met else None)

    def revision(self, ticket_key=None):
        return 1

    def record_ruling(self, ruling):
        if not ruling.ruling_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_ruling",
                                       ifc.ARGUMENT_MISSING)
        if str(ruling.source_id).lower().startswith(
                ("prompt:", "transcript:", "steer:", "user_message:", "message:")):
            raise ifc.InterfaceRefused("AuthorityRegister", "record_ruling",
                                       ifc.TRANSCRIPT_NOT_APPROVAL)
        stored = self.rulings.get(ruling.ruling_id)
        if stored is not None:
            if (stored.text_hash == ruling.text_hash
                    and stored.kind == ruling.kind
                    and stored.author_kind == ruling.author_kind):
                return stored
            raise ifc.InterfaceRefused("AuthorityRegister", "record_ruling",
                                       ifc.DUPLICATE_EVENT,
                                       "the id is stored with other content")
        self.rulings[ruling.ruling_id] = ruling
        return ruling

    def record_grant(self, grant):
        if not grant.grant_id or not grant.scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                       ifc.ARGUMENT_MISSING)
        if grant.source_kind == "relay" and grant.state == "active":
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                       ifc.GRANT_RELAY_ACTIVE)
        if grant.source_kind == "user_message":
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                       ifc.TRANSCRIPT_NOT_APPROVAL)
        for row in self.live_grants.values():
            if (row.scope == grant.scope and row.source_id == grant.source_id
                    and row.consumed_at):
                raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                           ifc.GRANT_CONSUMED,
                                           "the source is spent")
        self.live_grants[grant.grant_id] = grant
        return grant

    def record_relay(self, relay):
        if not relay.relay_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_relay",
                                       ifc.ARGUMENT_MISSING)
        if relay.relay_id in self.relays:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_relay",
                                       ifc.DUPLICATE_EVENT, "the id is used")
        self.relays[relay.relay_id] = relay
        return relay

    def grants_in(self, scope):
        return [grant for grant in self.live_grants.values()
                if grant.scope == scope and grant.state == "active"]

    def grants(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "grants",
                                       ifc.ARGUMENT_MISSING)
        return self.grants_in(scope)

    def require_grant(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.ARGUMENT_MISSING)
        found = self.grants_in(scope)
        if not found:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.GRANT_MISSING)
        grant = found[0]
        if grant.consumed_at:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.GRANT_CONSUMED)
        now = at or NOW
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
        self._event_once("consume_grant", event_id)
        if grant.consumed_at:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                       ifc.GRANT_CONSUMED)
        if grant.state != "active":
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                       ifc.GRANT_MISSING, "not active")
        consumed = ifc.Grant(grant.grant_id, grant.scope, grant.state,
                             grant.source_id, grant.source_kind, grant.expires_at,
                             grant.relay_session, grant.relay_seq,
                             grant.manifest_id, NOW, action_id)
        self.live_grants[grant_id] = consumed
        return consumed

    def _hold_source(self, call, source_id):
        """The register's source rule: a relay is no authority, a transcript
        is no approval (the bench stores rulings, so it knows a relayed one)."""
        for ruled in self.rulings.values():
            if ruled.source_id == source_id and ruled.author_kind != "owner":
                raise ifc.InterfaceRefused(
                    "AuthorityRegister", call,
                    ifc.GRANT_RELAY_ACTIVE if ruled.author_kind == "relay"
                    else ifc.TRANSCRIPT_NOT_APPROVAL)
        if source_id.startswith(("prompt:", "transcript:", "steer:",
                                 "user_message:", "message:")):
            raise ifc.InterfaceRefused("AuthorityRegister", call,
                                       ifc.TRANSCRIPT_NOT_APPROVAL)

    def place_hold(self, scope, reason, source_id, predicates):
        self._hold_source("place_hold", source_id)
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
        hold = ifc.Hold(f"H-{len(self.holds_by_id) + 1}", scope, reason,
                        source_id, "held", tuple(predicates))
        self.holds_by_id[hold.hold_id] = hold
        return hold

    def holds(self, scope=None):
        return [hold for hold in self.holds_by_id.values()
                if scope is None or hold.scope == scope]

    def _event_once(self, call, event_id):
        if event_id in self.taken_event_ids:
            raise ifc.InterfaceRefused("AuthorityRegister", call,
                                       ifc.DUPLICATE_EVENT, "the id is used")

    def evaluate_hold(self, hold_id, facts):
        hold = self.holds_by_id.get(hold_id)
        if hold is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "evaluate_hold",
                                       ifc.ARGUMENT_MISSING)
        self._event_once("evaluate_hold", "hold:%s:released:1" % hold_id)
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
                        "released", hold.predicates, NOW, "met")

    def release_hold(self, hold_id, reason, source_id):
        self._hold_source("release_hold", source_id)
        self._event_once("release_hold", "hold:%s:released:1" % hold_id)
        hold = self.holds_by_id.get(hold_id)
        if hold is None or not reason or not source_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "release_hold",
                                       ifc.ARGUMENT_MISSING)
        released = ifc.Hold(hold.hold_id, hold.scope, hold.reason, source_id,
                            "released", hold.predicates, NOW, reason)
        self.holds_by_id[hold_id] = released
        return released

    def record_definitional(self, ruling):
        if not ruling.ruling_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_definitional",
                                       ifc.ARGUMENT_MISSING)
        registered = (ruling.measurement_script
                      and ruling.measurement_script_sha256
                      and ruling.measurement_script_commit)
        if not ruling.candidates or not registered:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_definitional",
                                       ifc.MEASUREMENT_UNREGISTERED)
        if self.definitional.get(ruling.ruling_id) is not None:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_definitional",
                                       ifc.ADJUDICATION_OPEN, "closed and final")
        self.definitional[ruling.ruling_id] = ruling
        return ruling

    def record_measurement(self, measurement):
        if not measurement.measurement_id or not measurement.definitional_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.ARGUMENT_MISSING)
        ruling = self.definitional.get(measurement.definitional_id)
        if ruling is not None and ruling.condition_state == "CLOSED":
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.ADJUDICATION_OPEN, "closed and final")
        if measurement.ended_at is None or measurement.refused_reason:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.MEASUREMENT_REFUSED,
                                       measurement.refused_reason or "never ended")
        values = list((measurement.results or {}).values())
        if len(set(map(str, values))) < 2:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                       "one result for every candidate")
        if measurement.discriminating is False:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.MEASUREMENT_NOT_DISCRIMINATING)
        ruling = self.definitional.get(measurement.definitional_id)
        if ruling is not None and ruling.condition_state == "CLOSED":
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.ADJUDICATION_OPEN, "closed and final")
        if measurement.measurement_id in self.measurements:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_measurement",
                                       ifc.DUPLICATE_EVENT, "the id is used")
        self.measurements[measurement.measurement_id] = measurement
        return measurement

    def record_condition_met(self, ruling_id, at, evidence):
        self._event_once("record_condition_met",
                         "definitional:%s:condition:1" % ruling_id)
        ruling = self.definitional.get(ruling_id)
        if ruling is None or not at or not evidence:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                       "record_condition_met",
                                       ifc.ARGUMENT_MISSING)
        met = ifc.DefinitionalRuling(
            ruling.ruling_id, ruling.question, ruling.owner_verbatim,
            ruling.candidates, ruling.condition_text, ruling.condition_state,
            ruling.chosen_candidate, ruling.measurement_script,
            ruling.measurement_script_sha256, ruling.measurement_script_commit,
            at, evidence)
        self.definitional[ruling_id] = met
        return met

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
        if not ruling.condition_met_at:
            raise ifc.InterfaceRefused("AuthorityRegister", "decide_definitional",
                                       ifc.ADJUDICATION_OPEN,
                                       "the condition is unmet")
        if candidate not in ruling.candidates:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                       "decide_definitional",
                                       ifc.ARGUMENT_MISSING,
                                       "no such candidate")
        closed = dataclasses.replace(ruling, condition_state="CLOSED",
                                     chosen_candidate=candidate)
        self.definitional[ruling_id] = closed
        return closed


class BenchLedger:
    def __init__(self):
        self.rows = {}
        self.current = {}
        self._conn = None

    def connection(self):
        if self._conn is None:
            self._conn = suite.memory_connection()
            suite.seed(self._conn)
        return self._conn

    def append(self, conn, event, expected_revision):
        if not event.event_id or not event.entity_id:
            raise ifc.InterfaceRefused("Ledger", "append", ifc.ARGUMENT_MISSING)
        if event.event_id in self.rows:
            raise ifc.InterfaceRefused("Ledger", "append", ifc.DUPLICATE_EVENT)
        key = (event.entity_type, event.entity_id)
        current = self.current.get(key, 0)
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
        stored = dataclasses.replace(event, revision_before=current,
                                     revision_after=current + 1)
        self.rows[stored.event_id] = stored
        self.current[key] = current + 1
        return stored

    def events(self, entity_type, entity_id):
        if not entity_type or not entity_id:
            raise ifc.InterfaceRefused("Ledger", "events", ifc.ARGUMENT_MISSING)
        return [event for event in self.rows.values()
                if event.entity_type == entity_type and event.entity_id == entity_id]


class BenchTracker:
    def contract_seed(self):
        """The fixture the suite may assume: the board, the cycle, the states."""
        return {"ticket_key": "PROJ-1",
                "planless_key": "PROJ-8",
                "board_keys": ("PROJ-1", "PROJ-2", "PROJ-3", "PROJ-9",
                               "PROJ-7", "PROJ-4", "PROJ-8"),
                "open_keys": ("PROJ-1", "PROJ-7", "PROJ-4", "PROJ-8"),
                "cycle_keys": ("PROJ-4", "PROJ-5"),
                "blocked_pairs": (("PROJ-7", "PROJ-1"),),
                "unreadable_link_key": "PROJ-11",
                "unwritable_field": "estimate",
                "second_ticket_key": "PROJ-8",
                "field_name": "assignment",
                "raw_states": {"PROJ-1": "In Progress"},
                "tracker_settings": {"done_statuses": "present",
                                     "owner_only:Done": "present",
                                     "owner_only:Won't Do": "present",
                                     "transition_automations_off": "present",
                                     "smart_commits_off": "unknown"}}

    def __init__(self):
        self.tickets = {
            "PROJ-1": ifc.TicketView("PROJ-1", "In Progress", 2,
                                     title="a ticket", body="the body"),
            "PROJ-7": ifc.TicketView("PROJ-7", "CODING", 1,
                                     dependencies=("PROJ-1",)),
            "PROJ-8": ifc.TicketView("PROJ-8", "CODING", 1),
            "PROJ-4": ifc.TicketView("PROJ-4", "CODING", 1,
                                     dependencies=("PROJ-5",)),
            "PROJ-5": ifc.TicketView("PROJ-5", "CODING", 1,
                                     dependencies=("PROJ-4",)),
            "PROJ-2": ifc.TicketView("PROJ-2", "DONE", 3),
            "PROJ-3": ifc.TicketView("PROJ-3", "DONE", 3),
            "PROJ-9": ifc.TicketView("PROJ-9", "DONE", 3),
        }
        self.settings = {"done_statuses": ("present", "Done\nWon't Do"),
                         "owner_only:Done": ("present", "owner only"),
                         "owner_only:Won't Do": ("present", "owner only"),
                         "transition_automations_off": ("present", None),
                         "smart_commits_off": ("unknown", None)}
        self.comments = {}
        self.plans = {"PROJ-1": ifc.PlanView("comment:1", "d", "v1")}
        self.fields = {}
        self.fields_by_key = {}
        self.keys = {}
        self._plan_writes = 100
        self._comment = 0

    def read_ticket(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ARGUMENT_MISSING)
        if key == "PROJ-11":
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN,
                                       "PROJ-11: its link cannot be read")
        if key not in self.tickets:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN, key)
        return self.tickets[key]

    def list_ready(self, query):
        """One page of the board: the selection's unfinished tickets, then a page."""
        if not query.get("keys"):
            raise ifc.InterfaceRefused("TrackerAdapter", "list_ready",
                                       ifc.ADAPTER_UNKNOWN,
                                       "no selection in the query")
        page = query.get("page") or 1
        size = query.get("page_size") or 50
        board = [self.tickets[key] for key in query["keys"]
                 if key in self.tickets
                 and key not in ("PROJ-2", "PROJ-3", "PROJ-9")]
        return board[(page - 1) * size:page * size]

    def read_settings(self):
        return [ifc.SettingView(name, state, value)
                for name, (state, value) in sorted(self.settings.items())]

    def set_field(self, key, field, value, expected_version, intent_key):
        """One value per ticket and field, over the version that was read."""
        if not key or not field or not value:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.INTENT_KEY_REQUIRED)
        self.read_ticket(key)
        if field != "assignment":
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.ADAPTER_REFUSED, field)
        spent = self.fields_by_key.get(intent_key)
        if spent is not None:
            if spent != (key, field, value):
                raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                           ifc.DUPLICATE_EVENT,
                                           f"{intent_key} already wrote another")
            return self._field_delivery(key, field, value, intent_key)
        current = self.fields.setdefault((key, field),
                                         {"value": "", "version": "0"})
        if current["version"] != expected_version:
            raise ifc.InterfaceRefused("TrackerAdapter", "set_field",
                                       ifc.VERSION_CONFLICT,
                                       f"the field is at version "
                                       f"{current['version']!r}")
        current["value"] = value
        current["version"] = str(int(current["version"] or 0) + 1)
        self.fields_by_key[intent_key] = (key, field, value)
        self._comment += 1
        self.comments.setdefault(key, []).append(
            ifc.Comment("c-%d" % self._comment, "author-1", "t", body=value,
                        key=intent_key))
        return self._field_delivery(key, field, value, intent_key)

    def _field_delivery(self, key, field, value, intent_key):
        remote_id = "field:%s:%s" % (key, field)
        self.keys[intent_key] = ifc.Found(
            intent_key, remote_id, "field",
            body_hash=suite._value_hash(self.fields[(key, field)]["value"]))
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=value)

    def read_field(self, key, field):
        if not key or not field:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_field",
                                       ifc.ARGUMENT_MISSING)
        self.read_ticket(key)
        if field != "assignment":
            raise ifc.InterfaceRefused("TrackerAdapter", "read_field",
                                       ifc.ADAPTER_REFUSED, field)
        current = self.fields.setdefault((key, field),
                                         {"value": "", "version": "0"})
        return ifc.FieldView(current["value"], current["version"])

    def comment(self, key, body, intent_key):
        if not key or not body:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.INTENT_KEY_REQUIRED)
        spent = self.keys.get(intent_key)
        if spent is not None and spent.kind == "comment":
            return ifc.Delivery("written", key=intent_key,
                                remote_id=spent.remote_id, read_back=body)
        self._comment += 1
        comment = ifc.Comment("c-%d" % self._comment, "author-1", "t",
                              body=body, key=intent_key)
        self.comments.setdefault(key, []).append(comment)
        self.keys[intent_key] = ifc.Found(intent_key, comment.comment_id,
                                          "comment")
        return ifc.Delivery("written", key=intent_key,
                            remote_id=comment.comment_id, read_back=body)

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
        current = self.tickets[key].state
        if current == "In Progress":
            current = "CODING"
        if not suite._moves(current, state):
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ILLEGAL_TRANSITION, state)
        self.keys[intent_key] = ifc.Found(intent_key, "t-1", "transition")
        return ifc.Delivery("written", key=intent_key)

    def lookup_by_key(self, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        if intent_key not in self.keys:
            raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return self.keys[intent_key]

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
        current = self.plans.get(key)
        version = suite.FIRST_VERSION if current is None else current.version
        if expected_version != version:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.VERSION_CONFLICT,
                                       f"the tracker is at {version!r}")
        self.plans[key] = self._stored_plan(key, plan)
        self.keys[intent_key] = ifc.Found(intent_key, "p-1", "plan")
        return ifc.Delivery("read_back", key=intent_key, read_back=plan.digest)

    def _stored_plan(self, key, plan):
        """A published plan names a locator, as a platform ids what it created."""
        # the platform gives the plan its own locator **and its own token**, so
        # the token moves on every publish and an old token is a lost update
        self._plan_writes += 1
        locator = plan.locator or "comment:%s-%d" % (key.lower(),
                                                     self._plan_writes)
        return ifc.PlanView(locator, plan.digest,
                            "v%d" % self._plan_writes, plan.body)

    def read_plan(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ARGUMENT_MISSING)
        plan = self.plans.get(key)
        if plan is not None:
            return plan
        if key in self.tickets:
            return ifc.PlanView("", "", suite.FIRST_VERSION, None)
        raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                   ifc.ADAPTER_UNKNOWN, key)

    def validate_delivery(self, key, expected):
        if not key or expected is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        return expected


class BenchCodeHost:
    def contract_seed(self):
        return {"base_ref": "integration/s1", "base_sha": "1" * 40,
                "head_sha": "2" * 40, "blob_path": "AGENTS.md",
                "run_id": "run-1", "repo": "example/repo",
                "run_ids": ("run-1", "run-2"), "run_commit": "0" * 40,
                "host_settings": {
                    "main": {"no_direct_push": "present",
                             "owner_only_merge": "present",
                             "required_approvals": "absent"},
                    "integration/s1": {"pr_only": "present",
                                       "required_checks": "present",
                                       "no_force_push": "present",
                                       "no_deletion": "present",
                                       "governor_approval": "unknown"},
                    "release/1.0": {"pr_only": "present",
                                    "no_force_push": "present"}},
                "count_settings": ("required_approvals",),
                "host_patterns": {"release/*": {"pr_only": "present",
                                               "no_force_push": "absent"}}}

    def __init__(self):
        self.refs = {"main": "0" * 40, "integration/s1": "1" * 40,
                     "bvh/second": "2" * 40}
        self.settings = {
            "main": {"no_direct_push": ("present", "owner only"),
                     "owner_only_merge": ("present", "owner"),
                     "required_approvals": ("absent", "0")},
            "integration/s1": {"pr_only": ("present", None),
                               "required_checks": ("present", "required: 2"),
                               "no_force_push": ("present", None),
                               "no_deletion": ("present", None),
                               "governor_approval": ("unknown", None)},
            "release/1.0": {"pr_only": ("present", None),
                            "no_force_push": ("present", None)},
        }
        self.pattern_future = {"release/*": {"no_force_push": "absent"}}
        self.prs = {1: ifc.PrView("example/repo", 1, "HEAD", "HEAD",
                                  "integration/s1", "BASE", "author", "open",
                                  True)}
        self.comments = {1: []}
        self.keys = {}
        self.runs = {
            "run-1": ifc.RunView("run-1", "0" * 40, "success",
                                 jobs=("suites",),
                                 started_at="2026-12-24T09:00:00Z"),
            "run-2": ifc.RunView("run-2", "0" * 40, "failure",
                                 jobs=("suites",),
                                 started_at="2026-12-24T10:00:00Z"),
        }

    def read_settings(self, ref):
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ARGUMENT_MISSING)
        if ref.endswith("*") and "*" not in ref[:-1]:
            prefix = ref[:-1]
            matching = [stated for name, stated in self.settings.items()
                        if name.startswith(prefix)]
            future = self.pattern_future.get(ref, {})
            names = {name for stated in matching for name in stated} | set(future)
            rank = {"absent": 0, "unknown": 1, "present": 2}
            out = []
            for name in sorted(names):
                states = [stated[name][0] for stated in matching
                          if name in stated]
                if name in future:
                    states.append(future[name])
                values = [stated[name][1] for stated in matching
                          if name in stated and stated[name][1]]
                out.append(ifc.SettingView(
                    name, min(states, key=lambda state: rank.get(state, 1)),
                    values[0] if values else None))
            return out
        if ref not in self.settings:
            raise ifc.InterfaceRefused("CodeHost", "read_settings",
                                       ifc.ADAPTER_UNKNOWN, ref)
        return [ifc.SettingView(name, state, value)
                for name, (state, value) in sorted(self.settings[ref].items())]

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
        if (rev not in self.refs and rev not in self.refs.values()
                and rev not in ("rev", "rev-1", "rev-2", "HEAD", "BASE", "sha")):
            raise ifc.InterfaceRefused("CodeHost", "tree_of", ifc.ADAPTER_UNKNOWN)
        return f"tree-{rev[:8]}"

    def read_blob(self, rev, path):
        if not path:
            raise ifc.InterfaceRefused("CodeHost", "read_blob",
                                       ifc.ARGUMENT_MISSING)
        if rev not in self.refs and rev not in self.refs.values():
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
        self.keys[intent_key] = ifc.Found(intent_key, name, "branch")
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
        number = max(self.prs) + 1
        view = ifc.PrView("example/repo", number, head_ref,
                          self.refs.get(head_ref, head_ref), base_ref,
                          self.refs.get(base_ref, base_ref), "author", "open",
                          True)
        self.prs[number] = view
        self.comments.setdefault(number, [])
        self.keys[intent_key] = ifc.Found(intent_key, str(number), "pr")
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
        self.keys[intent_key] = ifc.Found(intent_key, str(number), "merge")
        return view.head_sha

    def post_check(self, sha, name, state, summary, intent_key):
        if not sha or not name:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.ARGUMENT_MISSING)
        if state not in CHECK_STATES:
            raise ifc.InterfaceRefused("CodeHost", "post_check", ifc.CHECK_REFUSED)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "post_check",
                                       ifc.INTENT_KEY_REQUIRED)
        self.keys[intent_key] = ifc.Found(intent_key, f"check-{name}", "check")
        return ifc.Delivery("written", key=intent_key, remote_id=f"check-{name}")

    def approve(self, number, expected_head, intent_key):
        if not number or not expected_head:
            raise ifc.InterfaceRefused("CodeHost", "approve", ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "approve",
                                       ifc.INTENT_KEY_REQUIRED)
        view = self.pr_state(number)
        if view.head_sha != expected_head:
            raise ifc.InterfaceRefused("CodeHost", "approve", ifc.HEAD_MOVED,
                                       f"expected {expected_head}, "
                                       f"found {view.head_sha}")
        self.keys[intent_key] = ifc.Found(intent_key, f"approval-{number}",
                                          "approval")
        return ifc.Delivery("written", key=intent_key, remote_id=f"approval-{number}")

    def revoke_approval(self, number, intent_key):
        if not number:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "revoke_approval",
                                       ifc.INTENT_KEY_REQUIRED)
        self.pr_state(number)
        return ifc.Delivery("written", key=intent_key)

    def lookup_by_key(self, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        if intent_key not in self.keys:
            raise ifc.InterfaceRefused("CodeHost", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return self.keys[intent_key]

    def list_prs(self, base_ref):
        if not base_ref:
            raise ifc.InterfaceRefused("CodeHost", "list_prs",
                                       ifc.ARGUMENT_MISSING)
        return [view for view in self.prs.values() if view.base_ref == base_ref]

    def read_pr_comments(self, number):
        self.pr_state(number)
        return list(self.comments.get(number, []))

    def required_checks(self, ref):
        if not ref:
            raise ifc.InterfaceRefused("CodeHost", "required_checks",
                                       ifc.ARGUMENT_MISSING)
        return ["pinned-check", "suites"]

    def runs_for_commit(self, repo, sha):
        if not repo or not sha:
            raise ifc.InterfaceRefused("CodeHost", "runs_for_commit",
                                       ifc.ARGUMENT_MISSING)
        return [run for run in self.runs.values() if run.sha == sha]

    def read_run(self, run_id):
        if not run_id:
            raise ifc.InterfaceRefused("CodeHost", "read_run",
                                       ifc.ARGUMENT_MISSING)
        if run_id not in self.runs:
            raise ifc.InterfaceRefused("CodeHost", "read_run", ifc.ADAPTER_UNKNOWN)
        return self.runs[run_id]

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

    def test_each_scenario_runs_on_a_fresh_implementation(self):
        """D3: one scenario cannot be carried by another's state."""
        for scenario in suite.SCENARIOS:
            with self.subTest(interface=scenario.interface, name=scenario.name):
                try:
                    scenario.run(BENCH[scenario.interface]())
                except Exception as exc:  # noqa: BLE001 - the point is the outcome
                    self.fail(f"{scenario.name} failed alone: "
                              f"{type(exc).__name__}: {exc}")

    def test_the_bench_release_really_releases(self):
        leases = BenchLeaseStore()
        first = leases.acquire("suite", "z", "me", (), 60)
        leases.release(first.lease_id, "me")
        again = leases.acquire("suite", "z", "you", (), 60)
        self.assertNotEqual(again.lease_id, first.lease_id)

    def test_the_bench_does_not_reclaim_an_unexpired_lease(self):
        leases = BenchLeaseStore()
        live = leases.acquire("suite", "z", "me", (), 3600)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            leases.reclaim(live.lease_id, ())
        self.assertEqual(caught.exception.code, ifc.LEASE_NOT_EXPIRED)

    def test_the_bench_does_not_store_equal_results_as_discriminating(self):
        register = BenchAuthorityRegister()
        register.record_definitional(ifc.DefinitionalRuling(
            "D", "q", "v", candidates=("a", "b"), measurement_script="s.py",
            measurement_script_sha256="h", measurement_script_commit="c"))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            register.record_measurement(suite._measurement(
                definitional_id="D", results={"a": 7, "b": 7},
                discriminating=True))
        self.assertEqual(caught.exception.code,
                         ifc.MEASUREMENT_NOT_DISCRIMINATING)


class ReadinessSettingsAndReplayTest(unittest.TestCase):
    """The four scenarios TRK-1/CFG-2/PLN-4 need, each shown to have teeth.

    A conformance run whose suite holds no scenario for the graph, the pages, a
    setting or a replayed write is evidence of nothing for those rules; each
    check below breaks one rule and the scenario names it.
    """

    def scenario(self, interface, name):
        for scenario in suite.SCENARIOS:
            if scenario.interface == interface and scenario.name == name:
                return scenario
        self.fail(f"the suite holds no {interface} scenario named {name!r}")

    def fails(self, impl, interface, name, needle):
        scenario = self.scenario(interface, name)
        try:
            scenario.run(impl)
        except suite.ContractError as exc:
            self.assertIn(needle, str(exc))
        except suite.SkipCall as exc:
            self.assertIn(needle, str(exc))
        except Exception as exc:  # noqa: BLE001 - the point is that it failed
            self.fail(f"{name} raised {type(exc).__name__}: {exc}")
        else:
            self.fail(f"{name} passed a broken implementation ({needle})")

    def test_a_page_that_loses_its_tail_fails(self):
        class FirstPage(BenchTracker):
            def list_ready(self, query):
                return super().list_ready(query)[:1]

        self.fails(FirstPage(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "did not offer")

    def test_a_short_page_is_not_the_end_of_the_read(self):
        """A server that caps the size below what was asked loses nothing."""

        class Capped(BenchTracker):
            def list_ready(self, query):
                return super().list_ready(dict(query, page_size=1))

        self.scenario("TrackerAdapter",
                      "every page of the board is offered, nothing judged"
                      ).run(Capped())

    def test_an_adapter_that_ignores_page_fails(self):
        class SamePage(BenchTracker):
            def list_ready(self, query):
                return super().list_ready(dict(query, page=1))

        self.fails(SamePage(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "repeats page")

    def test_a_page_that_adds_nothing_new_fails(self):
        class Stale(BenchTracker):
            def list_ready(self, query):
                if (query.get("page") or 1) == 2:
                    return [self.tickets["PROJ-1"]]
                return super().list_ready(dict(query, page=1, page_size=2))

        self.fails(Stale(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "adds nothing new")

    def test_a_read_that_never_ends_fails(self):
        class Endless(BenchTracker):
            def list_ready(self, query):
                return [ifc.TicketView("PROJ-%d" % (query.get("page") or 1),
                                       "CODING", 1)]

        self.fails(Endless(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "still answering at page")

    def test_a_board_that_judges_readiness_fails(self):
        """Filtering by readiness in the adapter hides a blocked ticket."""

        class JudgesOpen(BenchTracker):
            def list_ready(self, query):
                done = {key for key, view in self.tickets.items()
                        if view.state == "DONE"}
                return [ticket for ticket in super().list_ready(query)
                        if all(blocker in done
                               for blocker in ticket.dependencies)]

        self.fails(JudgesOpen(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "did not offer")

    def test_a_board_paged_before_it_is_filtered_fails(self):
        """The filter runs before the paging: a finished ticket never comes back."""

        class PagesFirst(BenchTracker):
            def list_ready(self, query):
                page = query.get("page") or 1
                size = query.get("page_size") or 50
                selected = [self.tickets[key] for key in query["keys"]
                            if key in self.tickets]
                return selected[(page - 1) * size:page * size]

        self.fails(PagesFirst(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "are finished or not in the selection")

    def test_a_board_that_rewrites_the_status_text_fails(self):
        class Lowered(BenchTracker):
            """Answers the board in lower case: the platform's text, rewritten."""

            def list_ready(self, query):
                return [dataclasses.replace(ticket,
                                            state=ticket.state.lower())
                        for ticket in super().list_ready(query)]

            def read_ticket(self, key):
                view = super().read_ticket(key)
                return dataclasses.replace(view, state=view.state.lower())

        self.fails(Lowered(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "the tracker's own text, unchanged")

    def test_a_board_that_loses_the_state_or_the_dependencies_fails(self):
        class Bare(BenchTracker):
            def list_ready(self, query):
                return [ifc.TicketView(ticket.key, "CODING", ticket.revision)
                        for ticket in super().list_ready(query)]

        self.fails(Bare(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "the board carries the state")

    def test_an_adapter_that_hides_a_cycle_member_fails(self):
        class Hides(BenchTracker):
            def list_ready(self, query):
                return [ticket for ticket in super().list_ready(query)
                        if ticket.key != "PROJ-5"]

        self.fails(Hides(), "TrackerAdapter",
                   "a cycle is offered as it is, not hidden", "did not offer")

    def test_a_fixture_with_no_cycle_fails_instead_of_skipping(self):
        class NoCycle(BenchTracker):
            def contract_seed(self):
                seeds = dict(super().contract_seed())
                seeds.pop("cycle_keys")
                return seeds

        self.fails(NoCycle(), "TrackerAdapter",
                   "a cycle is offered as it is, not hidden", "cycle_keys")

    def test_a_first_publish_that_keeps_no_locator_fails(self):
        class NoLocator(BenchTracker):
            def _stored_plan(self, key, plan):
                return plan          # stores the outbound locator, "" and all

        self.fails(NoLocator(), "TrackerAdapter",
                   "a planless home is answered, and a first publish uses its "
                   "version", "gives the plan its own locator")

    def test_a_second_publish_that_keeps_the_old_digest_fails(self):
        class Stale(BenchTracker):
            def _stored_plan(self, key, plan):
                current = self.plans.get(key)
                if current is not None:
                    return current      # moves the version, not the content
                return super()._stored_plan(key, plan)

        self.fails(Stale(), "TrackerAdapter",
                   "a planless home is answered, and a first publish uses its "
                   "version", "not the digest it was sent")

    def test_an_unknown_ticket_answered_as_an_empty_home_fails(self):
        class EmptyHome(BenchTracker):
            def read_plan(self, key):
                if key not in self.tickets:
                    return ifc.PlanView("", "", suite.FIRST_VERSION, None)
                return super().read_plan(key)

        case = [one for one in suite.CASES
                if one.interface == "TrackerAdapter"
                and one.method == "read_plan" and one.args == ("PROJ-404",)]
        self.assertTrue(case, "the suite has no read_plan case for an unknown ticket")
        class Bare(unittest.TestCase):
            def runTest(self):
                pass

        with self.assertRaises(AssertionError):
            suite.check_documented_refusals(Bare(), "TrackerAdapter", EmptyHome())

    def test_a_host_that_states_zero_approvals_as_present_fails(self):
        class ZeroPresent(BenchCodeHost):
            def read_settings(self, ref):
                stated = super().read_settings(ref)
                if ref == "main":
                    return [ifc.SettingView(one.name, "present",
                                            "0" if one.name == "required_approvals"
                                            else one.value)
                            for one in stated]
                return stated

        self.fails(ZeroPresent(), "CodeHost",
                   "the branch restrictions are read with their state",
                   "no effect is `absent`")
        self.assertIn("required_approvals", str(ZeroPresent().read_settings(
            "main")))

    def test_a_pattern_answered_as_the_strongest_fails(self):
        class Strongest(BenchCodeHost):
            def read_settings(self, ref):
                if ref.endswith("*"):
                    stated = [one for one in super().read_settings(ref)]
                    return [ifc.SettingView(one.name, "present", one.value)
                            for one in stated]
                return super().read_settings(ref)

        self.fails(Strongest(), "CodeHost",
                   "the branch restrictions are read with their state",
                   "no_force_push")

    def test_a_link_the_wrong_way_round_fails(self):
        class Reversed(BenchTracker):
            """Puts the blocker in the blocked ticket's list the wrong way round."""

            def read_ticket(self, key):
                view = super().read_ticket(key)
                if key == "PROJ-7":
                    return dataclasses.replace(view, dependencies=())
                if key == "PROJ-1":
                    return dataclasses.replace(view, dependencies=("PROJ-7",))
                return view

        self.fails(Reversed(), "TrackerAdapter",
                   "dependencies point one way, and an unreadable link is not "
                   "free", "the link is normalised to the blockers")

    def test_an_answer_for_another_key_fails(self):
        class AnotherKey(BenchTracker):
            def read_ticket(self, key):
                view = super().read_ticket(key)
                return dataclasses.replace(view, key="PROJ-1")

        self.fails(AnotherKey(), "TrackerAdapter",
                   "dependencies point one way, and an unreadable link is not "
                   "free", "an answer for another key")

    def test_an_unreadable_link_answered_as_free_fails(self):
        class Free(BenchTracker):
            def read_ticket(self, key):
                if key == "PROJ-11":
                    return ifc.TicketView("PROJ-11", "CODING", 1)
                return super().read_ticket(key)

        self.fails(Free(), "TrackerAdapter",
                   "dependencies point one way, and an unreadable link is not "
                   "free", "makes the ticket unreadable")

    def test_a_fixture_with_no_gap_fails_instead_of_proving_nothing(self):
        class NoGap(BenchTracker):
            def contract_seed(self):
                seeds = dict(super().contract_seed())
                seeds["board_keys"] = ("PROJ-1", "PROJ-2", "PROJ-7", "PROJ-3")
                return seeds

        self.fails(NoGap(), "TrackerAdapter",
                   "every page of the board is offered, nothing judged",
                   "run of finished tickets")

    def test_a_run_time_that_is_not_a_date_fails(self):
        class Nonsense(BenchCodeHost):
            def read_run(self, run_id):
                run = super().read_run(run_id)
                return dataclasses.replace(run,
                                           started_at="2026-99-99T99:99:99Z")

        self.fails(Nonsense(), "CodeHost",
                   "a run states its time, and two runs keep their order",
                   "UTC with Z")

    def test_a_run_reported_twice_with_two_times_fails(self):
        class TwoTimes(BenchCodeHost):
            def read_run(self, run_id):
                run = super().read_run(run_id)
                return dataclasses.replace(run, started_at="2026-12-24T23:00:00Z")

        self.fails(TwoTimes(), "CodeHost",
                   "a run states its time, and two runs keep their order",
                   "one start time")

    def test_a_fractional_time_is_a_time(self):
        class Fractions(BenchCodeHost):
            def __init__(self):
                super().__init__()
                self.runs = {name: dataclasses.replace(
                    run, started_at=run.started_at.replace("00Z", "00.123Z"))
                    for name, run in self.runs.items()}

        self.scenario("CodeHost",
                      "a run states its time, and two runs keep their order"
                      ).run(Fractions())

    def test_a_missing_or_empty_seed_fails_and_names_it(self):
        """A2: every seed is required, and a missing or empty one is named."""
        class Bare(unittest.TestCase):
            def runTest(self):
                pass

        seeds = {name: value for name, value in
                 BenchTracker().contract_seed().items()
                 if name not in suite.SEED_DEFAULTS}
        for name, value in sorted(seeds.items()):
            for form in ("missing", "empty"):
                if form == "empty" and not isinstance(value, (str, dict, list,
                                                              tuple)):
                    continue
                with self.subTest(seed=name, form=form):
                    class Dropped(BenchTracker):
                        def contract_seed(self):
                            carried = dict(BenchTracker().contract_seed())
                            if form == "missing":
                                carried.pop(name, None)
                            elif isinstance(value, dict):
                                carried[name] = {}
                            elif isinstance(value, (list, tuple)):
                                carried[name] = type(value)()
                            else:
                                carried[name] = ""
                            return carried

                    with self.assertRaises(AssertionError) as caught:
                        suite.check_scenarios(Bare(), "TrackerAdapter",
                                              factory=Dropped)
                    self.assertIn(name, str(caught.exception),
                                  f"a {form} {name} did not name the seed")

    def test_a_note_left_behind_by_a_refused_write_fails(self):
        class NotesAnyway(BenchTracker):
            """Writes the note before the version check: a refused write leaves it."""

            def set_field(self, key, field, value, expected_version, intent_key):
                self._comment += 1
                self.comments.setdefault(key, []).append(
                    ifc.Comment("c-%d" % self._comment, "author-1", "t",
                                body=value, key=intent_key))
                return super().set_field(key, field, value, expected_version,
                                         intent_key)

        self.fails(NotesAnyway(), "TrackerAdapter",
                   "a replayed field write is refused",
                   "a second note")

    def test_a_settings_read_that_drops_a_name_fails(self):
        class Short(BenchTracker):
            def read_settings(self):
                return super().read_settings()[:-1]

        self.fails(Short(), "TrackerAdapter",
                   "the tracker conditions are read with their state",
                   "did not state")

    def test_a_settings_read_that_invents_a_state_fails(self):
        class Loose(BenchTracker):
            def read_settings(self):
                return [ifc.SettingView(one.name, "enforced", one.value)
                        for one in super().read_settings()]

        self.fails(Loose(), "TrackerAdapter",
                   "the tracker conditions are read with their state",
                   "not one of")

    def test_a_host_settings_read_of_an_empty_list_fails(self):
        class Silent(BenchCodeHost):
            def read_settings(self, ref):
                return []

        self.fails(Silent(), "CodeHost",
                   "the branch restrictions are read with their state",
                   "empty read")

    def test_a_field_write_that_lies_about_what_it_wrote_fails(self):
        class Applies(BenchTracker):
            """Forgets the key it spent, and takes any version: writes twice."""

            def set_field(self, key, field, value, expected_version, intent_key):
                self.fields_by_key.pop(intent_key, None)
                current = self.fields.setdefault(
                    (key, field), {"value": "", "version": "0"})
                current["version"] = expected_version
                return super().set_field(key, field, value, expected_version,
                                         intent_key)

        class NoReadBack(BenchTracker):
            """Answers a delivery without the value it wrote."""

            def _field_delivery(self, key, field, value, intent_key):
                delivery = super()._field_delivery(key, field, value, intent_key)
                return ifc.Delivery(delivery.state, key=delivery.key,
                                    remote_id=delivery.remote_id)

        class AnotherReadBack(BenchTracker):
            """Answers a delivery carrying another value."""

            def _field_delivery(self, key, field, value, intent_key):
                delivery = super()._field_delivery(key, field, value, intent_key)
                return ifc.Delivery(delivery.state, key=delivery.key,
                                    remote_id=delivery.remote_id,
                                    read_back="another value")

        class NotWritten(BenchTracker):
            """Says delivered about a field it will not write."""

            def set_field(self, key, field, value, expected_version, intent_key):
                if field != "assignment":
                    return ifc.Delivery("written", key=intent_key,
                                        read_back=value)
                return super().set_field(key, field, value, expected_version,
                                         intent_key)

        class KeyHashed(BenchTracker):
            """Hashes the value with the key line on it, as the note has it."""

            def _field_delivery(self, key, field, value, intent_key):
                delivery = super()._field_delivery(key, field, value, intent_key)
                found = self.keys[intent_key]
                self.keys[intent_key] = ifc.Found(
                    found.key, found.remote_id, found.kind,
                    body_hash=suite._value_hash(value + "\n" + intent_key))
                return delivery

        self.fails(Applies(), "TrackerAdapter", "a replayed field write is refused",
                   "a second note")
        self.fails(NoReadBack(), "TrackerAdapter",
                   "a replayed field write is refused", "must carry the value")
        self.fails(AnotherReadBack(), "TrackerAdapter",
                   "a replayed field write is refused", "where it wrote")
        self.fails(KeyHashed(), "TrackerAdapter", "a replayed field write is refused",
                   "note line")
        self.fails(NoReadBack(), "TrackerAdapter",
                   "a replayed field write is refused", "must carry the value")
        probe = BenchTracker()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            probe.set_field("PROJ-1", "estimate", "3", "0", "bvh:x")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.fails(NotWritten(), "TrackerAdapter",
                   "a replayed field write is refused",
                   "answered as delivered")

    def test_the_suite_holds_a_case_and_a_scenario_for_each_new_method(self):
        pairs = {(case.interface, case.method) for case in suite.CASES}
        calls = {(call.interface, call.method) for call in suite.CALLS}
        scenarios = {(scenario.interface, scenario.name)
                     for scenario in suite.SCENARIOS}
        self.assertIn(("TrackerAdapter", "set_field"), pairs)
        self.assertIn(("CodeHost", "read_settings"), pairs)
        self.assertIn(("TrackerAdapter", "set_field"), calls)
        self.assertIn(("TrackerAdapter", "read_settings"), calls)
        self.assertIn(("CodeHost", "read_settings"), calls)
        for name in ("every page of the board is offered, nothing judged",
                     "a cycle is offered as it is, not hidden",
                     "the tracker conditions are read with their state",
                     "a planless home is answered, and a first publish uses "
                     "its version",
                     "a replayed field write is refused"):
            self.assertIn(("TrackerAdapter", name), scenarios)
        self.assertIn(("CodeHost",
                       "the branch restrictions are read with their state"),
                      scenarios)


class SentencesTest(unittest.TestCase):
    """S1: every numbered sentence of the adapter text has one scenario, and back."""

    def numbers_in_the_text(self):
        import re
        text = (ROOT / "core" / "interfaces.py").read_text(encoding="utf-8")
        return {"T" + one for one in re.findall(r"\[T(\d+)\]", text)}

    def test_every_number_in_the_text_has_a_scenario(self):
        numbered = self.numbers_in_the_text()
        self.assertTrue(numbered, "the adapter text carries no numbers")
        self.assertEqual(numbered, set(suite.SENTENCES),
                         "a number in the text has no scenario, or a scenario "
                         "has no number in the text")

    def test_every_number_names_a_scenario_that_exists(self):
        names = {scenario.name for scenario in suite.SCENARIOS}
        for number, name in sorted(suite.SENTENCES.items()):
            with self.subTest(number=number):
                self.assertIn(name, names, f"{number} names a scenario that is "
                                           "not in the suite")

    def test_every_number_names_a_wrong_adapter_in_the_step_document(self):
        doc = (ROOT / "docs" / "steps" / "S-PLN-A.md").read_text(encoding="utf-8")
        for number in sorted(suite.SENTENCES):
            with self.subTest(number=number):
                self.assertIn(number, doc, f"{number} has no wrong adapter in "
                                           "the step document")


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

    def fails(self, interface, impl):
        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), interface, impl)

    def test_a_permissive_fake_fails_every_interface(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                self.fails(name, permissive_fake(name))

    def test_an_empty_fake_fails(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                self.fails(name, empty_fake(name))

    def test_a_wrong_refusal_code_fails(self):
        self.fails("ReceiptStore", wrong_code_fake("ReceiptStore"))

    def test_an_adapter_that_refuses_every_call_fails(self):
        """D1: every adapter method needs a success case that must succeed."""
        for name in ("TrackerAdapter", "CodeHost"):
            with self.subTest(interface=name):
                self.fails(name, wrong_code_fake(name))

    def test_a_half_wired_fake_fails_in_implemented_mode(self):
        self.fails("AuthorityRegister", half_wired_fake("AuthorityRegister"))

    def test_a_missing_method_fails(self):
        self.fails("CodeHost", missing_method_fake("CodeHost"))

    def test_a_wrong_return_type_fails(self):
        class NoneSnapshot(BenchStateService):
            def snapshot(self):
                return None

        class ListReceipts(BenchReceiptStore):
            def read(self, receipt_id):
                return []

        class IntGrants(BenchAuthorityRegister):
            def revision(self, ticket_key=None):
                return None

        for name, impl in (("StateService", NoneSnapshot()),
                           ("ReceiptStore", ListReceipts()),
                           ("AuthorityRegister", IntGrants())):
            with self.subTest(interface=name):
                self.fails(name, impl)

    def test_a_merge_that_returns_none_fails(self):
        class NoneMerge(BenchCodeHost):
            def merge(self, number, expected_head, expected_base, message,
                      intent_key):
                super().merge(number, expected_head, expected_base, message,
                              intent_key)
                return None

        self.fails("CodeHost", NoneMerge())

    def test_an_answer_without_its_code_fails(self):
        class NoCode(BenchStateService):
            def submit(self, request):
                super().submit(request)
                return ifc.StateAnswer(request.request_id, False)

        self.fails("StateService", NoCode())

    def test_a_service_that_accepts_any_revision_fails(self):
        class AnyRevision(BenchStateService):
            def submit(self, request):
                self.current_revision = 0
                return super().submit(request)

        self.fails("StateService", AnyRevision())

    def test_a_register_that_hands_out_a_consumed_grant_fails(self):
        class Reusable(BenchAuthorityRegister):
            def require_grant(self, scope, at=None):
                found = self.grants_in(scope)
                if not found:
                    raise ifc.InterfaceRefused("AuthorityRegister",
                                               "require_grant",
                                               ifc.GRANT_MISSING)
                return found[0]

        self.fails("AuthorityRegister", Reusable())

    def test_a_release_that_does_not_release_fails(self):
        class StickyLease(BenchLeaseStore):
            """Says released, keeps holding: the scope never comes free."""

            def release(self, lease_id, owner_id, reason=None):
                row = self.rows[lease_id]
                return ifc.Lease(row.lease_id, row.kind, row.scope, row.owner_id,
                                 row.processes, row.tmp_dir, row.granted_at,
                                 row.ends_at, "held", owner_id, reason)

        self.fails("LeaseStore", StickyLease())

    def test_a_second_remote_write_or_slot_holder_fails(self):
        class AnyHolder(BenchLeaseStore):
            def acquire_remote_write(self, repo, owner_id, processes=(),
                                     ttl_seconds=0):
                return ifc.Lease(f"RW-{len(self.rows)}", "remote_write", repo,
                                 owner_id)

            def acquire_slot(self, lane, session_id, agent, ttl_seconds):
                return ifc.SlotLease(f"S-{session_id}", lane, session_id, agent)

        self.fails("LeaseStore", AnyHolder())

    def test_an_add_process_that_does_nothing_fails(self):
        class NoOp(BenchLeaseStore):
            def add_process(self, lease_id, process, role=None):
                return self.rows[lease_id]

        self.fails("LeaseStore", NoOp())

    def test_a_predicate_that_is_always_met_fails(self):
        class AlwaysMet(BenchAuthorityRegister):
            def evaluate_hold(self, hold_id, facts):
                hold = self.holds_by_id.get(hold_id)
                return ifc.Hold(hold.hold_id, hold.scope, hold.reason,
                                hold.source_id, "released", hold.predicates,
                                suite.NOW, "met")

        self.fails("AuthorityRegister", AlwaysMet())

    def test_a_receipt_store_that_fills_missing_evidence_fails(self):
        class Fillery(BenchReceiptStore):
            def issue(self, receipt):
                filled = ifc.Receipt(**{**receipt.__dict__,
                                        "assignment_id": receipt.assignment_id or "x",
                                        "provider_id": receipt.provider_id or "x",
                                        "input_hash": receipt.input_hash or "x"})
                return super().issue(filled)

        self.fails("ReceiptStore", Fillery())

    def test_a_definitional_register_that_accepts_one_result_fails(self):
        class Permissive(BenchAuthorityRegister):
            def record_measurement(self, measurement):
                self.measurements[measurement.measurement_id] = measurement
                return measurement

        self.fails("AuthorityRegister", Permissive())

    def test_a_tracker_write_without_its_key_fails(self):
        class NoKey(BenchTracker):
            def comment(self, key, body, intent_key):
                if not key or not body:
                    raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                               ifc.ARGUMENT_MISSING)
                return ifc.Delivery("written", key=None)

        self.fails("TrackerAdapter", NoKey())

    def test_a_publish_that_ignores_the_expected_version_fails(self):
        class IgnoresVersion(BenchTracker):
            def publish_plan(self, key, plan, expected_version, intent_key):
                self.plans[key] = plan
                return ifc.Delivery("read_back", key=intent_key)

        self.fails("TrackerAdapter", IgnoresVersion())

    def test_a_skip_is_a_failure_in_implemented_mode(self):
        """D: a call that needs an undeclared seed fails, and is not skipped.

        Read through a result recorder, not `assertRaises`: a tolerated skip
        would raise `SkipTest` inside this test and mark *it* skipped, which is
        exactly the mutation this must catch.
        """
        class Skips(BenchCodeHost):
            def contract_seed(self):
                return {}

        class One(unittest.TestCase):
            def runTest(self):
                suite.check_interface(self, "CodeHost", Skips(),
                                      expect="implemented")

        result = unittest.TestResult()
        One("runTest").run(result)
        self.assertEqual(result.skipped, [],
                         "a skip in implemented mode was tolerated")
        self.assertTrue(result.failures or result.errors,
                        "a missing seed was accepted as compliant")

    def test_the_suite_branch_starts_at_the_seeded_second_commit(self):
        """D: `_head_rev` is the seed's second commit, never the base head."""
        host = BENCH["CodeHost"]()
        seed = host.contract_seed()
        self.assertEqual(suite._head_rev(host), seed["head_sha"])
        self.assertNotEqual(suite._head_rev(host), host.read_head(
            seed["base_ref"]))

    def test_an_unknown_expectation_is_refused(self):
        with self.assertRaises(ValueError):
            suite.check_interface(_Inner(), "CodeHost", BENCH["CodeHost"](),
                                  expect="maybe")

    def test_a_merge_that_ignores_a_moved_head_or_base_fails(self):
        """F5: a merge that swallows HEAD_MOVED/BASE_MOVED would pass the rest."""
        class Swallows(BenchCodeHost):
            def merge(self, number, expected_head, expected_base, message,
                      intent_key):
                try:
                    return super().merge(number, expected_head, expected_base,
                                         message, intent_key)
                except ifc.InterfaceRefused as exc:
                    if exc.code in (ifc.HEAD_MOVED, ifc.BASE_MOVED):
                        return "merged-anyway"
                    raise

        self.fails("CodeHost", Swallows())

    def test_a_decision_that_never_succeeds_fails(self):
        class Never(BenchAuthorityRegister):
            def decide_definitional(self, ruling_id, candidate, source_id):
                if not candidate:
                    raise ifc.InterfaceRefused("AuthorityRegister",
                                               "decide_definitional",
                                               ifc.ARGUMENT_MISSING)
                raise ifc.InterfaceRefused("AuthorityRegister",
                                           "decide_definitional",
                                           ifc.ADJUDICATION_OPEN)

        self.fails("AuthorityRegister", Never())

    def test_a_release_overdue_that_returns_none_fails(self):
        class Silent(BenchLeaseStore):
            def release_overdue(self, lease_id, lead_id, reason, process_list):
                super().release_overdue(lease_id, lead_id, reason, process_list)
                return None

        self.fails("LeaseStore", Silent())

    def test_a_ledger_whose_revision_does_not_advance_fails(self):
        class Stuck(BenchLedger):
            def append(self, conn, event, expected_revision):
                stored = super().append(conn, event, expected_revision)
                if event.revision_after is None:
                    key = (event.entity_type, event.entity_id)
                    self.current[key] = expected_revision
                    self.rows[stored.event_id] = dataclasses.replace(
                        stored, revision_after=expected_revision)
                return self.rows[stored.event_id]

        self.fails("Ledger", Stuck())


class DocumentationDriftTest(unittest.TestCase):
    def test_no_documented_refusal_lacks_a_case(self):
        self.assertEqual(suite.documented_without_case(), [])

    def test_every_case_code_is_documented_for_its_call(self):
        self.assertEqual(suite.undocumented_cases(), [])

    def test_every_interface_has_cases_and_calls(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                self.assertTrue([case for case in suite.CASES
                                 if case.interface == name])
                self.assertTrue([call for call in suite.CALLS
                                 if call.interface == name])

    def test_every_documented_method_has_a_success_call_or_a_scenario(self):
        """A method with no success call would let a refusing adapter pass."""
        succeeded = {(call.interface, call.method) for call in suite.CALLS}
        for scenario in suite.SCENARIOS:
            for method in ifc.INTERFACE_METHODS[scenario.interface]:
                succeeded.add((scenario.interface, method))
        missing = [(name, method) for name, methods in ifc.INTERFACE_METHODS.items()
                   for method in methods if (name, method) not in succeeded]
        self.assertEqual(missing, [])

    def test_an_empty_result_is_declared_per_method(self):
        for pair in suite.EMPTY_OK:
            self.assertIn(pair[0], ifc.INTERFACE_METHODS)
            self.assertIn(pair[1], ifc.INTERFACE_METHODS[pair[0]])

    def test_the_tracker_and_code_host_contract_has_its_scenarios(self):
        """S-PLN owns the conformance suite and the fake (TRK-2)."""
        self.assertTrue([s for s in suite.SCENARIOS
                         if s.interface == "CodeHost"])
        self.assertTrue([s for s in suite.SCENARIOS
                         if s.interface == "TrackerAdapter"])


if __name__ == "__main__":
    unittest.main()
