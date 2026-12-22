#!/usr/bin/env python3
"""sqlite_doubles — TEST CODE ONLY: a Ledger and a LeaseStore on the real schema.

These two are **test doubles**, not the implementations. P02 owns the ledger and
P05 the lease store; neither has been written yet, and these exist only so the
contract suite can be exercised against an implementation that really stores
things on `control.db` (foreign keys on, the guards live, the CHECKs live)
instead of in a dictionary. They are written from the docstrings in
`core/interfaces.py` and from the columns in `core/state_schema.py`, nothing
else: no policy, no clock, no side channel. When P02 and P05 land, their
implementations replace these in the suite, and this file stays as the smaller
reference they are measured against.

Both run twice in one process: every instance makes its own `:memory:` store,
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
