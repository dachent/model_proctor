#!/usr/bin/env python3
"""sqlite_doubles — TEST CODE ONLY: the four stores on the real schema.

These are **test doubles**, not the implementations. P02 owns the ledger, P05
the lease store, P04 the receipts and P07 the register; these exist only so the
contract suite can be exercised against an implementation that really stores
things on `control.db` (foreign keys on, the guards live, the CHECKs live)
instead of in a dictionary. They are written from the docstrings in
`core/interfaces.py` and from the columns in `core/state_schema.py`, nothing
else: no policy, no clock, no side channel. When the implementations land, they
replace these in the suite, and this file stays as the smaller reference they
are measured against.

Each runs twice in one process: every instance makes its own `:memory:` store,
and no connection is module-global.
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(_HERE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import contract_suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402

# The fixed clock the doubles use, so "expired" is a fact and not a race.
NOW = "2026-12-21T00:00:00"
LATER = "2026-12-21T01:00:00"


def _parse(text):
    """The one time shape, parsed without a clock or a timezone."""
    from datetime import datetime
    return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%S")


def _utc_shaped(text):
    """The one time shape (the double does not parse dates, only the shape)."""
    import re
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}",
                             str(text)))


def _store_refused(interface, call, error):
    """A guarded-table violation, said in the contract's own words."""
    text = str(error).lower()
    for marker, code in (
            ("grant_source_consumed", ifc.GRANT_CONSUMED),
            ("grant_already_consumed", ifc.GRANT_CONSUMED),
            ("grant_transition", ifc.ILLEGAL_TRANSITION),
            ("grant_not_active", ifc.GRANT_MISSING),
            ("definitional_closed", ifc.ADJUDICATION_OPEN),
            ("ruling_candidates_closed", ifc.ADJUDICATION_OPEN),
            ("measurement_final", ifc.ADJUDICATION_OPEN),
            ("receipt_already_passed", ifc.RECEIPT_EXISTS),
            ("unique constraint failed: receipts.id", ifc.RECEIPT_EXISTS),
            ("unique", ifc.DUPLICATE_EVENT)):
        if marker in text:
            return ifc.InterfaceRefused(interface, call, code, str(error))
    return ifc.InterfaceRefused(interface, call, ifc.SCHEMA_REFUSED, str(error))


def _insert(interface, call, conn, sql, args):
    """An INSERT whose guards refuse in the store, not in Python."""
    import sqlite3
    try:
        return conn.execute(sql, args)
    except sqlite3.IntegrityError as error:
        raise _store_refused(interface, call, error) from None


class SqliteLedger:
    """LED-1 on control.db: one event per revision of an entity, appends only."""

    def __init__(self):
        self._conn = contract_suite.memory_connection()
        contract_suite.seed(self._conn)

    def connection(self):
        return self._conn

    def _current(self, conn, entity_type, entity_id):
        row = conn.execute(
            "SELECT MAX(revision_after) FROM events "
            "WHERE entity_type=? AND entity_id=?", (entity_type, entity_id)
        ).fetchone()
        return int(row[0]) if row[0] is not None else 0

    def append(self, conn, event, expected_revision):
        # the argument and vocabulary checks come before the store is touched, so
        # they answer the same with a connection or without one
        if not event.event_id or not event.entity_id or not event.entity_type:
            raise ifc.InterfaceRefused("Ledger", "append", ifc.ARGUMENT_MISSING)
        if event.state_from and event.state_to:
            kind = (event.entity_type
                    if event.entity_type in schema.TRANSITIONS else "ticket")
            try:
                schema.check_transition(kind, event.state_from, event.state_to)
            except schema.StateRefused as exc:
                raise ifc.InterfaceRefused("Ledger", "append",
                                           ifc.ILLEGAL_TRANSITION,
                                           str(exc)) from None
        if conn is None:
            raise ifc.InterfaceRefused("Ledger", "append", ifc.ARGUMENT_MISSING,
                                       "no connection")
        if conn.execute("SELECT 1 FROM events WHERE id=?",
                        (event.event_id,)).fetchone():
            raise ifc.InterfaceRefused("Ledger", "append", ifc.DUPLICATE_EVENT)
        current = self._current(conn, event.entity_type, event.entity_id)
        if expected_revision != current:
            raise ifc.InterfaceRefused(
                "Ledger", "append", ifc.STALE_REVISION,
                f"expected {expected_revision}, current {current}")
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM events"
                           ).fetchone()[0]
        conn.execute(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
            "actor, actor_role, ticket_key, run_id, state_from, state_to, "
            "revision_before, revision_after, evidence_hash, sha256, "
            "register_revision, payload) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?, ?)",
            (event.event_id, seq, event.at, event.kind, event.entity_type,
             event.entity_id, event.actor, event.actor_role, event.ticket_key,
             event.run_id, event.state_from, event.state_to, current,
             current + 1, event.evidence_hash, event.sha256,
             event.register_revision, json.dumps(event.payload or {})))
        return ifc.Event(
            event.event_id, event.kind, event.entity_type, event.entity_id,
            event.at, event.actor, event.actor_role, event.ticket_key,
            event.run_id, event.state_from, event.state_to, current,
            current + 1, event.evidence_hash, event.sha256,
            event.register_revision, event.payload)

    def events(self, entity_type, entity_id):
        if not entity_type or not entity_id:
            raise ifc.InterfaceRefused("Ledger", "events", ifc.ARGUMENT_MISSING)
        rows = self._conn.execute(
            "SELECT * FROM events WHERE entity_type=? AND entity_id=? "
            "ORDER BY seq", (entity_type, entity_id)).fetchall()
        return [ifc.Event(row["id"], row["kind"], row["entity_type"],
                          row["entity_id"], row["at"], row["actor"],
                          row["actor_role"], row["ticket_key"], row["run_id"],
                          row["state_from"], row["state_to"],
                          row["revision_before"], row["revision_after"],
                          row["evidence_hash"], row["sha256"],
                          row["register_revision"],
                          json.loads(row["payload"] or "{}"))
                for row in rows]


class SqliteLeaseStore:
    """STO-2 / GOV-6 on control.db: one holder per scope, processes, slots."""

    def __init__(self):
        self._conn = contract_suite.memory_connection()
        self._count = 0

    def contract_seed(self):
        return {}

    # -- helpers ----------------------------------------------------------
    def _id(self, prefix):
        self._count += 1
        return "%s-%d" % (prefix, self._count)

    def _ends(self, ttl_seconds):
        return NOW if ttl_seconds <= 0 else LATER

    def _expired(self, ends_at):
        return ends_at <= NOW

    def _row(self, lease_id):
        return self._conn.execute("SELECT * FROM leases WHERE id=?",
                                  (lease_id,)).fetchone()

    def _lease(self, row):
        processes = tuple(
            ifc.ProcessIdentity(one["pid"], one["created_at"])
            for one in self._conn.execute(
                "SELECT pid, created_at FROM lease_processes WHERE lease_id=? "
                "ORDER BY pid", (row["id"],)).fetchall())
        return ifc.Lease(row["id"], row["kind"], row["scope"], row["owner_id"],
                         processes, row["tmp_dir"], row["granted_at"],
                         row["ends_at"], row["state"], row["release_owner_id"],
                         row["release_reason"], row["note"])

    def _held_on(self, kind, scope):
        group = ("run:" + scope.lower()
                 if kind in ("suite", "ab") else kind + ":" + scope.lower())
        for row in self._conn.execute(
                "SELECT id, kind, scope FROM leases "
                "WHERE state IN ('held', 'expired')").fetchall():
            other = ("run:" + row["scope"].lower()
                     if row["kind"] in ("suite", "ab")
                     else row["kind"] + ":" + row["scope"].lower())
            if other == group:
                return True
        return False

    # -- leases -----------------------------------------------------------
    def acquire(self, kind, scope, owner_id, processes=(), ttl_seconds=0,
                tmp_dir=None):
        if kind not in schema.LEASE_KINDS or not scope:
            raise ifc.InterfaceRefused("LeaseStore", "acquire",
                                       ifc.LEASE_INVALID)
        if not owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire",
                                       ifc.ARGUMENT_MISSING)
        if self._held_on(kind, scope):
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.LEASE_HELD)
        lease_id = self._id("L")
        self._conn.execute(
            "INSERT INTO leases(id, kind, scope, owner_id, tmp_dir, granted_at,"
            " ends_at, state) VALUES(?, ?, ?, ?, ?, ?, ?, 'held')",
            (lease_id, kind, scope, owner_id, tmp_dir, NOW,
             self._ends(ttl_seconds)))
        for process in processes or ():
            self._conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at) "
                "VALUES(?, ?, ?)",
                (lease_id, process.pid, process.created_at))
        return self._lease(self._row(lease_id))

    def add_process(self, lease_id, process, role=None):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "add_process",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held":
            raise ifc.InterfaceRefused("LeaseStore", "add_process",
                                       ifc.LEASE_NOT_HELD)
        self._conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, ?)",
            (lease_id, process.pid, process.created_at, role))
        return self._lease(self._row(lease_id))

    def release(self, lease_id, owner_id, reason=None):
        if not lease_id or not owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "release",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held" or row["owner_id"] != owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "release",
                                       ifc.LEASE_NOT_HELD)
        self._conn.execute(
            "UPDATE leases SET state='released', released_at=?, "
            "release_owner_id=?, release_reason=? WHERE id=?",
            (NOW, owner_id, reason, lease_id))
        return self._lease(self._row(lease_id))

    def release_overdue(self, lease_id, lead_id, reason, process_list):
        if not lease_id or not lead_id or not reason:
            raise ifc.InterfaceRefused("LeaseStore", "release_overdue",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held":
            raise ifc.InterfaceRefused("LeaseStore", "release_overdue",
                                       ifc.LEASE_NOT_HELD)
        if not self._expired(row["ends_at"]):
            raise ifc.InterfaceRefused("LeaseStore", "release_overdue",
                                       ifc.LEASE_NOT_EXPIRED)
        self._conn.execute("DELETE FROM lease_processes WHERE lease_id=?",
                           (lease_id,))
        for process in process_list or ():
            self._conn.execute(
                "INSERT INTO lease_processes(lease_id, pid, created_at) "
                "VALUES(?, ?, ?)", (lease_id, process.pid, process.created_at))
        self._conn.execute(
            "UPDATE leases SET state='released', released_at=?, "
            "release_owner_id=?, release_reason=? WHERE id=?",
            (NOW, lead_id, reason, lease_id))
        return self._lease(self._row(lease_id))

    def held(self, scope=None):
        rows = self._conn.execute(
            "SELECT id FROM leases WHERE state='held' ORDER BY id").fetchall()
        leases = [self._lease(self._row(row["id"])) for row in rows]
        return [lease for lease in leases
                if scope is None or lease.scope == scope]

    def reclaim(self, lease_id, live):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "reclaim",
                                       ifc.ARGUMENT_MISSING)
        row = self._row(lease_id)
        if row is None or row["state"] != "held":
            raise ifc.InterfaceRefused("LeaseStore", "reclaim",
                                       ifc.LEASE_NOT_HELD)
        if not self._expired(row["ends_at"]):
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
        self._conn.execute("UPDATE leases SET state='reclaimed' WHERE id=?",
                           (lease_id,))
        return self._lease(self._row(lease_id))

    def overdue(self, now=None, grace_seconds=60):
        """Held leases past their end **beyond the grace**, as page rows."""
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
        for row in self._conn.execute(
                "SELECT * FROM leases WHERE state='held' ORDER BY granted_at, id"
        ).fetchall():
            if not _utc_shaped(row["ends_at"]):
                pages.append({"lease_id": row["id"], "kind": row["kind"],
                              "scope": row["scope"], "owner_id": row["owner_id"],
                              "ends_at": row["ends_at"],
                              "page": "lease_unreadable",
                              "overdue_seconds": None})
                continue
            past = (_parse(when) - _parse(row["ends_at"])).total_seconds()
            if past > grace_seconds:
                pages.append({"lease_id": row["id"], "kind": row["kind"],
                              "scope": row["scope"], "owner_id": row["owner_id"],
                              "ends_at": row["ends_at"],
                              "page": "lease_overdue",
                              "overdue_seconds": int(past)})
        return pages

    def acquire_remote_write(self, repo, owner_id, processes=(), ttl_seconds=0):
        if not repo:
            raise ifc.InterfaceRefused("LeaseStore", "acquire_remote_write",
                                       ifc.LEASE_INVALID)
        if not owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire_remote_write",
                                       ifc.ARGUMENT_MISSING)
        return self.acquire("remote_write", repo, owner_id, processes,
                            ttl_seconds)

    # -- slots ------------------------------------------------------------
    def acquire_slot(self, lane, session_id, agent, ttl_seconds):
        if not lane or not session_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire_slot",
                                       ifc.ARGUMENT_MISSING)
        if self._conn.execute("SELECT 1 FROM slot_leases WHERE session_id=? "
                              "AND state='held'", (session_id,)).fetchone():
            raise ifc.InterfaceRefused("LeaseStore", "acquire_slot",
                                       ifc.LEASE_HELD)
        slot_id = self._id("S")
        self._conn.execute(
            "INSERT INTO slot_leases(id, lane, session_id, agent, taken_at, "
            "ends_at, state) VALUES(?, ?, ?, ?, ?, ?, 'held')",
            (slot_id, lane, session_id, agent, NOW,
             self._ends(ttl_seconds) if ttl_seconds else None))
        return self._slot(slot_id)

    def _slot(self, slot_id):
        row = self._conn.execute("SELECT * FROM slot_leases WHERE id=?",
                                 (slot_id,)).fetchone()
        return ifc.SlotLease(row["id"], row["lane"], row["session_id"],
                             row["agent"], row["taken_at"], row["ends_at"],
                             row["state"])

    def release_slot(self, slot_id, session_id):
        if not slot_id or not session_id:
            raise ifc.InterfaceRefused("LeaseStore", "release_slot",
                                       ifc.ARGUMENT_MISSING)
        row = self._conn.execute("SELECT * FROM slot_leases WHERE id=?",
                                 (slot_id,)).fetchone()
        if row is None or row["state"] != "held" or row["session_id"] != session_id:
            raise ifc.InterfaceRefused("LeaseStore", "release_slot",
                                       ifc.LEASE_NOT_HELD)
        self._conn.execute("UPDATE slot_leases SET state='released' WHERE id=?",
                           (slot_id,))
        return self._slot(slot_id)

    def held_slots(self, lane=None):
        rows = self._conn.execute(
            "SELECT * FROM slot_leases WHERE state='held' ORDER BY id"
        ).fetchall()
        return [self._slot(row["id"]) for row in rows
                if lane is None or row["lane"] == lane]


class SqliteReceiptStore:
    """LED-3 on control.db: the evidence fields, the origin and the tree."""

    def __init__(self):
        self._conn = contract_suite.memory_connection()
        contract_suite.seed(self._conn)

    def connection(self):
        return self._conn

    def _row(self, receipt_id):
        return self._conn.execute("SELECT * FROM receipts WHERE id=?",
                                  (receipt_id,)).fetchone()

    def _receipt(self, row):
        return ifc.Receipt(
            receipt_id=row["id"], ticket_key=row["ticket_key"],
            acceptance_item=row["acceptance_item"],
            assignment_id=row["assignment_id"],
            provider_kind=row["provider_kind"], provider_id=row["provider_id"],
            origin=row["origin"], input_hash=row["input_hash"],
            artifact_hash=row["artifact_hash"], tree_hash=row["tree_hash"],
            observed_tree_hash=row["observed_tree_hash"],
            terminal_status=row["terminal_status"],
            verified_tree=row["verified_tree"], usage_state=row["usage_state"],
            usage_id=row["usage_id"], issued_by=row["issued_by"],
            issued_at=row["issued_at"], evidence_hash=row["evidence_hash"])

    def issue(self, receipt):
        if receipt.receipt_id and self._conn.execute(
                "SELECT 1 FROM events WHERE id=?",
                ("receipt:%s" % receipt.receipt_id,)).fetchone():
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                        ifc.DUPLICATE_EVENT,
                                        "the event id belongs to another entity")
        for field in ifc.Receipt.EVIDENCE_FIELDS:
            if not getattr(receipt, field, None):
                raise ifc.InterfaceRefused(
                    "ReceiptStore", "issue", ifc.RECEIPT_INCOMPLETE,
                    f"{field} is empty")
        if receipt.origin == "spool":
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                        ifc.RECEIPT_SPOOL_SUPPLIED)
        if receipt.origin not in schema.RECEIPT_ORIGINS:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                        ifc.RECEIPT_ORIGIN_UNKNOWN,
                                        receipt.origin)
        if receipt.provider_kind not in schema.PROVIDER_KINDS:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                        ifc.RECEIPT_INCOMPLETE,
                                        "provider_kind")
        if receipt.tree_hash != receipt.observed_tree_hash:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                        ifc.RECEIPT_TREE_MISMATCH,
                                        "the observed tree is not the tree")
        if (receipt.terminal_status == "passed"
                and receipt.verified_tree != receipt.tree_hash):
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                        ifc.RECEIPT_TREE_MISMATCH,
                                        "a passed receipt verifies its own tree")
        if not receipt.receipt_id:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                        ifc.ARGUMENT_MISSING)
        _insert("ReceiptStore", "issue", self._conn,
                "INSERT INTO receipts(id, ticket_key, run_id, acceptance_item, "
            "assignment_id, provider_kind, provider_id, origin, input_hash, "
            "artifact_hash, tree_hash, observed_tree_hash, terminal_status, "
            "verified_tree, usage_id, usage_state, issued_by, issued_at, "
            "evidence_hash) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            (receipt.receipt_id, receipt.ticket_key, receipt.run_id,
             receipt.acceptance_item, receipt.assignment_id,
             receipt.provider_kind, receipt.provider_id, receipt.origin,
             receipt.input_hash, receipt.artifact_hash, receipt.tree_hash,
             receipt.observed_tree_hash, receipt.terminal_status,
             receipt.verified_tree, receipt.usage_id, receipt.usage_state,
             receipt.issued_by, receipt.issued_at, receipt.evidence_hash))
        return self._receipt(self._row(receipt.receipt_id))

    def read(self, receipt_id):
        if not receipt_id:
            raise ifc.InterfaceRefused("ReceiptStore", "read",
                                        ifc.ARGUMENT_MISSING)
        row = self._row(receipt_id)
        if row is None:
            raise ifc.InterfaceRefused("ReceiptStore", "read",
                                        ifc.RECEIPT_INCOMPLETE, receipt_id)
        return self._receipt(row)

    def validate(self, receipt_id, tree_hash):
        if not receipt_id:
            raise ifc.InterfaceRefused("ReceiptStore", "validate",
                                        ifc.ARGUMENT_MISSING)
        receipt = self.read(receipt_id)
        if receipt.tree_hash != tree_hash:
            raise ifc.InterfaceRefused("ReceiptStore", "validate",
                                        ifc.RECEIPT_TREE_MISMATCH, tree_hash)
        return receipt


class SqliteAuthorityRegister:
    """AUT-1/AUT-2/AUT-7 on control.db: rulings, grants, holds, definitional."""

    def __init__(self):
        self._conn = contract_suite.memory_connection()
        contract_suite.seed(self._conn)
        self._count = 0

    def connection(self):
        return self._conn

    def _id(self, prefix):
        self._count += 1
        return "%s-%d" % (prefix, self._count)

    # -- revisions --------------------------------------------------------
    def revision(self, ticket_key=None):
        """The ticket's own revision plus the standing rules, from the ledger."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(revision_after), 0) FROM events "
            "WHERE entity_type = 'ticket' AND entity_id = ?",
            (ticket_key or "",)).fetchone()
        return int(row[0]) if row[0] is not None else 0

    # -- rulings, grants, relays ------------------------------------------
    def record_ruling(self, ruling):
        if not ruling.ruling_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_ruling",
                                        ifc.ARGUMENT_MISSING)
        if ruling.author_kind == "owner" and str(ruling.source_id).lower(
                ).startswith(("prompt:", "transcript:", "steer:", "user_message:",
                              "message:")):
            raise ifc.InterfaceRefused("AuthorityRegister", "record_ruling",
                                        ifc.TRANSCRIPT_NOT_APPROVAL)
        _insert("AuthorityRegister", "record_ruling", self._conn,
                "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, manifest_id, created_at) VALUES(?, ?, ?, ?, "
            "?, ?, ?, ?, ?)",
            (ruling.ruling_id, ruling.kind, ruling.text, ruling.text_hash,
             ruling.source_id, ruling.author_kind, int(bool(ruling.verbatim)),
             ruling.manifest_id, ruling.created_at or NOW))
        return ruling

    def record_grant(self, grant):
        if not grant.grant_id or not grant.scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                        ifc.ARGUMENT_MISSING)
        if grant.source_kind == "user_message":
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                        ifc.TRANSCRIPT_NOT_APPROVAL)
        if grant.source_kind == "relay" and grant.state == "active":
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                        ifc.GRANT_RELAY_ACTIVE)
        if grant.state not in schema.GRANT_STATES:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_grant",
                                        ifc.ARGUMENT_MISSING, grant.state)
        _insert("AuthorityRegister", "record_grant", self._conn,
                "INSERT INTO grants(id, scope, state, source_id, source_kind, "
            "relay_session, relay_seq, manifest_id, expires_at, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (grant.grant_id, grant.scope, grant.state, grant.source_id,
             grant.source_kind, grant.relay_session, grant.relay_seq,
             grant.manifest_id, grant.expires_at, NOW))
        return grant

    def record_relay(self, relay):
        if not relay.relay_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_relay",
                                        ifc.ARGUMENT_MISSING)
        _insert("AuthorityRegister", "record_relay", self._conn,
                "INSERT INTO relays(id, session_id, session_name, seq, "
            "ruling_claimed, text, text_hash, created_at) VALUES(?, ?, ?, ?, ?, "
            "?, ?, ?)",
            (relay.relay_id, relay.session_id, relay.session_name, relay.seq,
             relay.ruling_claimed, relay.text, relay.text_hash,
             relay.created_at or NOW))
        return relay

    # -- grants -----------------------------------------------------------
    def _grant(self, row):
        return ifc.Grant(row["id"], row["scope"], row["state"],
                          row["source_id"], row["source_kind"],
                          row["expires_at"], row["relay_session"],
                          row["relay_seq"], row["manifest_id"],
                          row["consumed_at"], row["action_id"])

    def _live(self, scope, at):
        """Grants of the scope that could still authorise, newest first."""
        rows = self._conn.execute(
            "SELECT * FROM grants WHERE scope=? ORDER BY created_at, id",
            (scope,)).fetchall()
        return [row for row in rows
                if row["state"] in ("active", "OUTCOME_UNKNOWN")]

    def grants(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "grants",
                                        ifc.ARGUMENT_MISSING)
        when = at or NOW
        out = []
        for row in self._live(scope, when):
            if row["consumed_at"]:
                continue
            if row["expires_at"] and row["expires_at"] <= when:
                continue
            out.append(self._grant(row))
        return out

    def require_grant(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                        ifc.ARGUMENT_MISSING)
        when = at or NOW
        rows = self._conn.execute(
            "SELECT * FROM grants WHERE scope=? ORDER BY created_at, id",
            (scope,)).fetchall()
        if not rows:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                        ifc.GRANT_MISSING, scope)
        for row in rows:
            if row["consumed_at"]:
                raise ifc.InterfaceRefused("AuthorityRegister",
                                            "require_grant",
                                            ifc.GRANT_CONSUMED, row["id"])
        for row in rows:
            if row["expires_at"] and row["expires_at"] <= when:
                raise ifc.InterfaceRefused("AuthorityRegister",
                                            "require_grant",
                                            ifc.GRANT_EXPIRED, row["id"])
        live = self._live(scope, when)
        if not live:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                        ifc.GRANT_MISSING, scope)
        return self._grant(live[0])

    def consume_grant(self, grant_id, action_id, event_id):
        self._event_once("consume_grant", event_id)
        if not grant_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                        ifc.ARGUMENT_MISSING)
        row = self._conn.execute("SELECT * FROM grants WHERE id=?",
                                 (grant_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                        ifc.GRANT_MISSING, grant_id)
        if row["consumed_at"]:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                        ifc.GRANT_CONSUMED, grant_id)
        if row["expires_at"] and row["expires_at"] <= NOW:
            raise ifc.InterfaceRefused("AuthorityRegister", "consume_grant",
                                        ifc.GRANT_EXPIRED, grant_id)
        self._conn.execute("UPDATE grants SET consumed_at=?, action_id=?, "
                           "consumed_event_id=? WHERE id=?",
                           (NOW, action_id, event_id, grant_id))
        return self._grant(self._conn.execute(
            "SELECT * FROM grants WHERE id=?", (grant_id,)).fetchone())

    # -- holds ------------------------------------------------------------
    def _hold(self, row):
        predicates = tuple(
            ifc.HoldPredicate(one["predicate_type"], one["ticket_key"],
                               one["ticket_state"], one["repo"],
                               one["pr_number"], one["at_id"],
                               one["ruling_id"], one["due_at"])
            for one in self._conn.execute(
                "SELECT * FROM hold_predicates WHERE hold_id=? ORDER BY seq",
                (row["id"],)).fetchall())
        return ifc.Hold(row["id"], row["scope"], row["reason"],
                         row["source_id"], row["state"], predicates,
                         row["released_at"], row["release_reason"])

    def _event_once(self, call, event_id):
        if self._conn.execute("SELECT 1 FROM events WHERE id=?",
                              (event_id,)).fetchone():
            raise ifc.InterfaceRefused("AuthorityRegister", call,
                                        ifc.DUPLICATE_EVENT, "the id is used")

    def _hold_source(self, call, source_id):
        row = self._conn.execute("SELECT author_kind FROM rulings WHERE "
                                 "source_id=?", (source_id,)).fetchone()
        if row is not None and row["author_kind"] != "owner":
            raise ifc.InterfaceRefused(
                "AuthorityRegister", call,
                ifc.GRANT_RELAY_ACTIVE if row["author_kind"] == "relay"
                else ifc.TRANSCRIPT_NOT_APPROVAL)
        if str(source_id).startswith(("prompt:", "transcript:", "steer:",
                                      "user_message:", "message:")):
            raise ifc.InterfaceRefused("AuthorityRegister", call,
                                        ifc.TRANSCRIPT_NOT_APPROVAL)

    def place_hold(self, scope, reason, source_id, predicates):
        self._hold_source("place_hold", source_id)
        if not scope or not reason or not source_id:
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
        hold_id = self._id("H")
        self._conn.execute(
            "INSERT INTO owner_holds(id, scope, reason, source_id, state, "
            "created_at) VALUES(?, ?, ?, ?, 'held', ?)",
            (hold_id, scope, reason, source_id, NOW))
        for seq, predicate in enumerate(predicates, 1):
            self._conn.execute(
                "INSERT INTO hold_predicates(id, hold_id, seq, predicate_type, "
                "ticket_key, ticket_state, repo, pr_number, at_id, ruling_id, "
                "due_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self._id("P"), hold_id, seq, predicate.predicate_type,
                 predicate.ticket_key, predicate.ticket_state, predicate.repo,
                 predicate.pr_number, predicate.at_id, predicate.ruling_id,
                 predicate.due_at))
        return self._hold(self._conn.execute(
            "SELECT * FROM owner_holds WHERE id=?", (hold_id,)).fetchone())

    def holds(self, scope=None):
        rows = self._conn.execute(
            "SELECT * FROM owner_holds ORDER BY created_at, id").fetchall()
        return [self._hold(row) for row in rows
                if scope is None or row["scope"] == scope]

    def evaluate_hold(self, hold_id, facts):
        self._event_once("evaluate_hold", "hold:%s:released:1" % (hold_id,))
        if not hold_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "evaluate_hold",
                                        ifc.ARGUMENT_MISSING)
        row = self._conn.execute("SELECT * FROM owner_holds WHERE id=?",
                                 (hold_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "evaluate_hold",
                                        ifc.ARGUMENT_MISSING, hold_id)
        hold = self._hold(row)
        if hold.state == "released":
            return hold
        facts = facts or {}
        if all(_predicate_met(predicate, facts)
               for predicate in hold.predicates):
            self._conn.execute(
                "UPDATE owner_holds SET state='released', released_at=?, "
                "release_reason='every predicate met' WHERE id=?",
                (NOW, hold_id))
            return self._hold(self._conn.execute(
                "SELECT * FROM owner_holds WHERE id=?", (hold_id,)).fetchone())
        return hold

    def release_hold(self, hold_id, reason, source_id):
        self._hold_source("release_hold", source_id)
        self._event_once("release_hold", "hold:%s:released:1" % (hold_id,))
        if not hold_id or not reason or not source_id:
            raise ifc.InterfaceRefused("AuthorityRegister", "release_hold",
                                        ifc.ARGUMENT_MISSING)
        row = self._conn.execute("SELECT * FROM owner_holds WHERE id=?",
                                 (hold_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "release_hold",
                                        ifc.ARGUMENT_MISSING, hold_id)
        self._conn.execute(
            "UPDATE owner_holds SET state='released', released_at=?, "
            "release_reason=?, released_by=? WHERE id=?",
            (NOW, reason, source_id, hold_id))
        return self._hold(self._conn.execute(
            "SELECT * FROM owner_holds WHERE id=?", (hold_id,)).fetchone())

    # -- definitional -----------------------------------------------------
    def _ruling(self, row):
        candidates = tuple(one["candidate_key"] for one in self._conn.execute(
            "SELECT candidate_key FROM ruling_candidates WHERE definitional_id=? "
            "ORDER BY candidate_key", (row["id"],)).fetchall())
        return ifc.DefinitionalRuling(
            row["id"], row["question"], row["owner_verbatim"], candidates,
            row["condition_text"], row["condition_state"],
            row["chosen_candidate"], row["measurement_script_path"],
            row["measurement_script_sha256"],
            row["measurement_script_commit"], row["condition_met_at"],
            row["condition_evidence"])

    def _ruling_row(self, ruling_id):
        return self._conn.execute("SELECT * FROM definitional_rulings WHERE id=?",
                                  (ruling_id,)).fetchone()

    def record_definitional(self, ruling):
        if not ruling.ruling_id:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "record_definitional",
                                        ifc.ARGUMENT_MISSING)
        registered = (ruling.measurement_script
                      and ruling.measurement_script_sha256
                      and ruling.measurement_script_commit)
        if not ruling.candidates or not registered:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "record_definitional",
                                        ifc.MEASUREMENT_UNREGISTERED)
        _insert("AuthorityRegister", "record_definitional", self._conn,
                "INSERT INTO definitional_rulings(id, question, owner_verbatim, "
            "condition_text, condition_state, measurement_script_path, "
            "measurement_script_sha256, measurement_script_commit, "
            "condition_met_at, condition_evidence, created_at) VALUES(?, ?, ?, "
            "?, 'OPEN', ?, ?, ?, ?, ?, ?)",
            (ruling.ruling_id, ruling.question, ruling.owner_verbatim,
             ruling.condition_text, ruling.measurement_script,
             ruling.measurement_script_sha256,
             ruling.measurement_script_commit, ruling.condition_met_at,
             ruling.condition_evidence, NOW))
        for index, candidate in enumerate(ruling.candidates, 1):
            self._conn.execute(
                "INSERT INTO ruling_candidates(id, definitional_id, "
                "candidate_key, label) VALUES(?, ?, ?, ?)",
                ("%s-C%d" % (ruling.ruling_id, index), ruling.ruling_id,
                 candidate, candidate.upper()))
        return self._ruling(self._ruling_row(ruling.ruling_id))

    def record_measurement(self, measurement):
        if not measurement.measurement_id or not measurement.definitional_id:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "record_measurement",
                                        ifc.ARGUMENT_MISSING)
        if measurement.ended_at is None or measurement.refused_reason:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "record_measurement",
                                        ifc.MEASUREMENT_REFUSED,
                                        measurement.refused_reason
                                        or "never ended")
        values = list((measurement.results or {}).values())
        if len(set(map(str, values))) < 2 or measurement.discriminating is False:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "record_measurement",
                                        ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                        "one result for every candidate")
        _insert("AuthorityRegister", "record_measurement", self._conn,
                "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?)",
            (measurement.measurement_id, measurement.definitional_id,
             measurement.attempt_no, measurement.script_path,
             measurement.script_sha256, measurement.script_commit,
             measurement.run_by, measurement.started_at, measurement.ended_at,
             json.dumps(measurement.results or {}), 1))
        return measurement

    def record_condition_met(self, ruling_id, at, evidence):
        self._event_once("record_condition_met",
                         "definitional:%s:condition:1" % (ruling_id,))
        row = self._ruling_row(ruling_id) if ruling_id else None
        if row is None or not at or not evidence:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "record_condition_met",
                                        ifc.ARGUMENT_MISSING)
        self._conn.execute(
            "UPDATE definitional_rulings SET condition_met_at=?, "
            "condition_evidence=? WHERE id=?", (at, evidence, ruling_id))
        return self._ruling(self._ruling_row(ruling_id))

    def decide_definitional(self, ruling_id, candidate, source_id):
        if not candidate or not source_id:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "decide_definitional",
                                        ifc.ARGUMENT_MISSING)
        row = self._ruling_row(ruling_id)
        if row is None:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "decide_definitional",
                                        ifc.ARGUMENT_MISSING, ruling_id)
        if not row["condition_met_at"]:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "decide_definitional",
                                        ifc.ADJUDICATION_OPEN,
                                        "the condition is unmet")
        candidate_row = self._conn.execute(
            "SELECT id FROM ruling_candidates WHERE definitional_id=? AND "
            "candidate_key=?", (ruling_id, candidate)).fetchone()
        if candidate_row is None:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "decide_definitional",
                                        ifc.ARGUMENT_MISSING,
                                        "no such candidate")
        measurement = self._conn.execute(
            "SELECT id FROM measurements WHERE definitional_id=? AND "
            "discriminating=1 ORDER BY attempt_no DESC LIMIT 1",
            (ruling_id,)).fetchone()
        if measurement is None:
            raise ifc.InterfaceRefused("AuthorityRegister",
                                        "decide_definitional",
                                        ifc.MEASUREMENT_NOT_DISCRIMINATING,
                                        "no discriminating measurement")
        self._conn.execute(
            "UPDATE definitional_rulings SET condition_state='CLOSED', "
            "chosen_candidate=?, measurement_id=?, closed_at=? WHERE id=?",
            (candidate, measurement["id"], NOW, ruling_id))
        return self._ruling(self._ruling_row(ruling_id))


def _predicate_met(predicate, facts):
    """A fact the mapping does not carry is unmet, never met."""
    kind = predicate.predicate_type
    if kind == "ticket_status":
        return (facts.get("ticket_status", {}).get(predicate.ticket_key)
                == predicate.ticket_state)
    if kind == "pr_merged":
        return bool(facts.get("pr_merged", {}).get(predicate.repo, {})
                    .get(predicate.pr_number))
    if kind == "at_green":
        return bool(facts.get("at_green", {}).get(predicate.at_id))
    if kind == "ruling_present":
        return bool(facts.get("ruling_present", {}).get(predicate.ruling_id))
    if kind == "time":
        now = facts.get("now")
        return bool(now) and now >= predicate.due_at
    return False
