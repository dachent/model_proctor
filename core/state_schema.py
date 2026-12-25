#!/usr/bin/env python3
"""state_schema — the `control.db` and `trace.db` schema and state vocabulary.

One store for transitions (LED-1): tickets, runs, attempts and events, with a
revision compare-and-swap, unique event ids and an append-only event log;
before/after rows for every remote write keyed `bvh:<intent id>` (LED-4);
receipts with the #121 evidence fields, one passed receipt per tree (LED-3);
leases, slot leases and the remote-write lease as one kind of lease (STO-2,
GOV-6); the ruling/grant register with owner holds and typed release predicates
(AUT-1) and definitional rulings with candidates, a discriminating measurement
and a condition state (AUT-7); owner input (LED-6); usage with UNKNOWN distinct
from 0 (GOV-5); incidents; plans and their digests; the G0 manifest; sessions
imported from the bootstrap file; anchors, backups and restore drills; the
`model_proctor` loop state, advancement gate, findings and journals; and the
A/B verdict and waiver record.

Every list is closed and every closed column carries a CHECK generated from the
Python vocabulary above it, so a state column without a CHECK fails the schema
test. Every text key is NOT NULL (SQLite lets a bare TEXT PRIMARY KEY hold NULL,
which would give one row per NULL). Numbers are checked with `typeof` and are
non-negative where a count or a revision has no meaning below zero.

The schema is versioned. A file written by a newer code version, a file of an
unknown shape, an unreadable file and a zero-byte file all **refuse**; none of
them is ever opened as an empty store. Opening inspects the file *before* it
switches journal mode, so a refused file is byte-identical afterwards. A
right-version file is compared object by object with what the migrations
produce (tables, columns, indexes, triggers, CHECKs) and any difference is
`schema_incomplete`. A migration runs on a copy, on a connection with foreign
keys off and a `foreign_key_check` before commit, so a migration that rebuilds a
referenced table works; a failed one leaves the original byte-identical.

Stdlib only, Python 3.10.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import NamedTuple

# ---------------------------------------------------------------------------
# Vocabulary (LED-1). Closed lists; the transition tables are what a writer may
# follow, and a same-state edit is a CAS rather than a transition entry.
# ---------------------------------------------------------------------------

MISSION_STATES = ("CREATED", "ACTIVE", "PAUSED", "BLOCKED", "CANCELLED",
                  "COMPLETE")
MISSION_TRANSITIONS = {
    "CREATED": ("ACTIVE", "CANCELLED"),
    "ACTIVE": ("PAUSED", "BLOCKED", "COMPLETE", "CANCELLED"),
    "PAUSED": ("ACTIVE", "CANCELLED"),
    "BLOCKED": ("ACTIVE", "CANCELLED"),
    "COMPLETE": (),
    "CANCELLED": (),
}
MISSION_TERMINAL = ("COMPLETE", "CANCELLED")

# #121 ticket states (LED-1 R6) plus the plan states PLN-1..5 needs. PLN-3:
# the plan is published and read back before coding, so a draft reaches the
# published state first; PLAN_DRAFT -> PLAN_VERIFIED is not a legal transition.
TICKET_STATES = ("PLAN_DRAFT", "PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING",
                 "VERIFY", "REVIEW", "INTEGRATE", "DONE")
TICKET_TRANSITIONS = {
    "PLAN_DRAFT": ("PLAN_PUBLISHED",),
    "PLAN_PUBLISHED": ("PLAN_VERIFIED", "PLAN_DRAFT"),
    "PLAN_VERIFIED": ("CODING", "PLAN_DRAFT"),
    "CODING": ("VERIFY", "PLAN_VERIFIED"),
    "VERIFY": ("REVIEW", "CODING"),
    "REVIEW": ("INTEGRATE", "CODING"),
    "INTEGRATE": ("DONE", "CODING"),
    "DONE": (),
}
# 4.3 names no cancelled or dropped ticket state: DONE is the one exit, and a
# ticket that is dropped is closed as DONE with the closure record S6 owns.
TICKET_TERMINAL = ("DONE",)

RUN_STATES = ("CREATED", "ACTIVE", "PAUSED", "BLOCKED", "CANCELLED", "COMPLETE")
RUN_TRANSITIONS = {
    "CREATED": ("ACTIVE", "CANCELLED"),
    "ACTIVE": ("PAUSED", "BLOCKED", "COMPLETE", "CANCELLED"),
    "PAUSED": ("ACTIVE", "CANCELLED"),
    "BLOCKED": ("ACTIVE", "CANCELLED"),
    "COMPLETE": (),
    "CANCELLED": (),
}

ATTEMPT_STATES = ("OPEN", "COMPLETE", "FAILED", "CANCELLED")
ATTEMPT_TRANSITIONS = {
    "OPEN": ("COMPLETE", "FAILED", "CANCELLED"),
    "COMPLETE": (),
    "FAILED": (),
    "CANCELLED": (),
}

REMOTE_WRITE_STATES = ("INTENDED", "WRITTEN", "CONFIRMED", "OUTCOME_UNKNOWN",
                       "ABANDONED")
REMOTE_WRITE_TRANSITIONS = {
    "INTENDED": ("WRITTEN", "OUTCOME_UNKNOWN", "ABANDONED"),
    "WRITTEN": ("CONFIRMED", "OUTCOME_UNKNOWN"),
    "OUTCOME_UNKNOWN": ("CONFIRMED", "WRITTEN", "ABANDONED"),
    "CONFIRMED": (),
    "ABANDONED": (),
}

# LED-4: every kind of remote write the harness makes, a page included.
REMOTE_WRITE_KINDS = ("comment", "plan_publish", "pr_open", "pr_merge",
                      "prompt", "approval", "push", "status_write",
                      "anchor_post", "custody_export", "page", "field_write")
# A write that did not land is not a landing: `NOT_LANDED_CONFLICT` is its own
# end (review2 A8), so a reader who asks "landed?" is not told yes by a row whose
# `read_back` says otherwise.
REMOTE_WRITE_OUTCOMES = ("LANDED", "NOT_LANDED_CONFLICT", "NOT_FOUND",
                         "OUTCOME_UNKNOWN", "REFUSED")

# STO-2 and GOV-6 name these resources: a worktree, the test suite, an A/B run,
# a host session, a CI slot, and the one remote-write holder per repo. The
# remote-write lease is a kind here, not a second table.
LEASE_KINDS = ("worktree", "suite", "ab", "session", "ci", "remote_write")
LEASE_STATES = ("held", "released", "expired", "reclaimed")
LEASE_TRANSITIONS = {
    "held": ("released", "expired"),
    "expired": ("reclaimed", "released"),
    "released": (),
    "reclaimed": (),
}
SLOT_STATES = ("held", "released", "reclaimed")
GRANT_STATES = ("pending", "active", "expired", "revoked", "OUTCOME_UNKNOWN")
# 4.3 S2 R11: a grant used after a restore is held as OUTCOME_UNKNOWN, so the
# state is on the list. A relay may start reversible work inside a ruled scope
# and approves nothing, so a relay is never active (checked below).
GRANT_TRANSITIONS = {
    "pending": ("active", "expired", "revoked"),
    "active": ("expired", "revoked", "OUTCOME_UNKNOWN"),
    # entered only from `active`, and it resolves only back to it: a revoked
    # grant never reaches it, so it is never a route to usable
    "OUTCOME_UNKNOWN": ("active", "revoked"),
    "expired": ("revoked",),
    "revoked": (),
}
SOURCE_KINDS = ("owner_comment", "pr_comment", "g0_manifest", "relay",
                "user_message")
HOLD_STATES = ("held", "released")
HOLD_TRANSITIONS = {"held": ("released",), "released": ()}
PREDICATE_TYPES = ("ticket_status", "pr_merged", "at_green", "ruling_present",
                   "time")
CONDITION_STATES = ("OPEN", "CLOSED")
ATTRIBUTIONS = ("owner", "unattributed", "governor", "relayed", "unknown")
USAGE_STATES = ("reported", "unknown")
INCIDENT_STATUS = ("open", "closed")
INCIDENT_SOURCES = ("unmigrated", "json", "control.db")
VERDICTS = ("PASS", "FAIL", "NOT_MEASURED", "NO OUTPUT CHANGE", "INCOMPLETE")
ARMS = ("A", "B")
ANCHOR_STATES = ("posted", "confirmed", "withheld", "failed")
SPOOL_STATES = ("received", "answered", "refused", "expired")
JOURNAL_SOURCES = ("runner", "loop", "gate")
RECEIPT_STATUSES = ("passed", "failed", "aborted")
# LED-3 R11: a receipt records what the governor observed — a trusted command
# it ran, a code host's run for that SHA, or its own session. A spool request
# may ask for a receipt; it may never supply one (checked below).
RECEIPT_ORIGINS = ("governor", "trusted_command", "code_host_run", "spool")
PROVIDER_KINDS = ("session", "task", "command", "code_host_run")
DELIVERY_STATES = ("written", "read_back", "mismatch", "unknown")
RULING_KINDS = ("directive", "grant", "hold", "hold_release", "scope",
                "definitional", "owner_rule")
AUTHOR_KINDS = ("owner", "relay", "harness")
PLAN_STATES = ("DRAFT", "PUBLISHED", "VERIFIED", "SUPERSEDED")
PLAN_TRANSITIONS = {
    "DRAFT": ("PUBLISHED", "SUPERSEDED"),
    "PUBLISHED": ("VERIFIED", "DRAFT", "SUPERSEDED"),
    "VERIFIED": ("SUPERSEDED", "DRAFT"),
    "SUPERSEDED": (),
}
PLAN_TERMINAL = ("SUPERSEDED",)
EVENT_KINDS = ("state", "decision", "refusal", "receipt", "write", "anchor",
               "hold", "grant", "usage", "note", "lease", "incident",
               "session", "ruling", "measurement", "ab", "cap", "backup",
               "restore", "import", "page")
SESSION_STATES = ("imported", "active", "idle", "closed", "missing", "unreadable")
LOOP_STATES = ("bound", "unbound", "drifted", "stopped")
LOOP_JOB_STATES = ("pending", "running", "done", "failed", "unknown")
RESTORE_OUTCOMES = ("passed", "failed", "not_run")
TURN_OUTCOMES = ("open", "completed", "interrupted", "cancelled", "failed",
                 "unknown")
HOST_EVENT_KINDS = ("turn", "message", "steer", "cancel", "error")
AB_RUN_STATUSES = ("queued", "running", "complete", "failed", "aborted",
                   "incomplete")
AB_ITEM_RESULTS = ("same", "changed", "missing", "not_measured", "added")
FINDING_KINDS = ("delivered", "cleared", "toast")
# The council's own verdict words (S8 writes them; the record is here so a
# round row cannot carry free text where a verdict belongs).
COUNCIL_VERDICTS = ("PASS", "FAIL", "NOT CONVERGED", "VOID")
# The delegate's envelope statuses and its heartbeat reader's statuses, as the
# two files name them; the journal columns that carry them are closed lists too.
ENVELOPE_STATUSES = ("completed", "failed", "timeout", "interrupted", "killed",
                     "invalid", "refused", "internal_error",
                     "payload_running_detached")
PAYLOAD_STATUSES = ("ok", "absent", "empty", "corrupt", "stale", "unreadable",
                    "unavailable")
LOOP_OUTCOMES = ("ESCALATED", "NOMINAL", "UNKNOWN", "LOCKED", "DRIFT")
GATE_REASONS = ("job0_never_ran", "job0_stale", "job0_unknown", "job0_locked",
                "job0_drift", "stops_unresolved", "ok")

VOCABULARIES = {
    "mission": MISSION_STATES,
    "ticket": TICKET_STATES,
    "run": RUN_STATES,
    "attempt": ATTEMPT_STATES,
    "remote_write": REMOTE_WRITE_STATES,
    "remote_write_kind": REMOTE_WRITE_KINDS,
    "remote_write_outcome": REMOTE_WRITE_OUTCOMES,
    "lease": LEASE_STATES,
    "lease_kind": LEASE_KINDS,
    "slot": SLOT_STATES,
    "grant": GRANT_STATES,
    "source_kind": SOURCE_KINDS,
    "hold": HOLD_STATES,
    "predicate": PREDICATE_TYPES,
    "condition": CONDITION_STATES,
    "attribution": ATTRIBUTIONS,
    "usage": USAGE_STATES,
    "incident": INCIDENT_STATUS,
    "incident_source": INCIDENT_SOURCES,
    "verdict": VERDICTS,
    "arm": ARMS,
    "anchor": ANCHOR_STATES,
    "spool": SPOOL_STATES,
    "journal": JOURNAL_SOURCES,
    "receipt_status": RECEIPT_STATUSES,
    "receipt_origin": RECEIPT_ORIGINS,
    "provider_kind": PROVIDER_KINDS,
    "delivery": DELIVERY_STATES,
    "ruling": RULING_KINDS,
    "author": AUTHOR_KINDS,
    "plan": PLAN_STATES,
    "event_kind": EVENT_KINDS,
    "session": SESSION_STATES,
    "loop": LOOP_STATES,
    "loop_job": LOOP_JOB_STATES,
    "restore_outcome": RESTORE_OUTCOMES,
    "turn_outcome": TURN_OUTCOMES,
    "host_event_kind": HOST_EVENT_KINDS,
    "ab_run_status": AB_RUN_STATUSES,
    "ab_item_result": AB_ITEM_RESULTS,
    "finding": FINDING_KINDS,
    "council_verdict": COUNCIL_VERDICTS,
    "envelope_status": ENVELOPE_STATUSES,
    "payload_status": PAYLOAD_STATUSES,
    "loop_outcome": LOOP_OUTCOMES,
}

TRANSITIONS = {
    "mission": MISSION_TRANSITIONS,
    "ticket": TICKET_TRANSITIONS,
    "run": RUN_TRANSITIONS,
    "attempt": ATTEMPT_TRANSITIONS,
    "remote_write": REMOTE_WRITE_TRANSITIONS,
    "lease": LEASE_TRANSITIONS,
    "grant": GRANT_TRANSITIONS,
    "hold": HOLD_TRANSITIONS,
    "plan": PLAN_TRANSITIONS,
}
TRANSITION_KINDS = tuple(TRANSITIONS)
TERMINAL = {
    "mission": MISSION_TERMINAL,
    "ticket": TICKET_TERMINAL,
    "run": MISSION_TERMINAL,
    "attempt": ("COMPLETE", "FAILED", "CANCELLED"),
    "remote_write": ("CONFIRMED", "ABANDONED"),
    "lease": ("released", "reclaimed"),
    "grant": ("revoked",),
    "hold": ("released",),
    "plan": PLAN_TERMINAL,
}
# LED-1: every change, same-state edits included, is a compare-and-swap on the
# entity's revision. These are the kinds that carry one.
CAS_KINDS = ("mission", "ticket", "run", "attempt")
# Kinds guarded by a rule stronger than a revision column, named so that no
# lifecycle is left with neither. remote_write: the result row's primary key is
# the intent id, so a second result for one intent cannot be written at all.
GUARDED_WITHOUT_CAS = {
    "remote_write": "one result row per intent (primary key)",
    "lease": "one holder per exclusive group (unique index, held or expired)",
    "grant": "one consume (trigger), one live grant per source and scope",
    "hold": "release needs its reason (CHECK)",
    "plan": "one row per ticket and digest (unique index)",
}


class StateRefused(ValueError):
    """A state, a transition or a vocabulary word the schema does not allow."""

    def __init__(self, code, kind, from_state=None, to_state=None, detail=None):
        self.code = code
        self.kind = kind
        self.from_state = from_state
        self.to_state = to_state
        self.detail = detail
        super().__init__(detail or
                         f"{code}: {kind} {from_state!r} -> {to_state!r}")


def states(kind):
    """The closed state list for one entity kind; a typo is loud."""
    if kind not in TRANSITIONS:
        raise KeyError(f"unknown transition kind {kind!r}; "
                       f"known: {list(TRANSITION_KINDS)}")
    return list(VOCABULARIES[kind])


def transition_allowed(kind, from_state, to_state):
    """True for a listed transition and for a same-state CAS edit.

    A kind with a closed list but no transition table (an incident, a session,
    a receipt origin) is a typed refusal, not a KeyError: `check_transition`
    says so, and this one answers False for every pair. Only a word that is not
    a vocabulary at all is a programming error.
    """
    if kind not in TRANSITIONS:
        if kind in VOCABULARIES:
            return False
        raise KeyError(f"unknown transition kind {kind!r}; "
                       f"known: {list(TRANSITION_KINDS)}")
    if from_state == to_state:
        return from_state in VOCABULARIES[kind]
    return to_state in TRANSITIONS[kind].get(from_state, ())


def check_transition(kind, from_state, to_state):
    """None when allowed; StateRefused naming the pair when not.

    A state outside the closed list is `unknown_state` whether it is the source
    or the target, so "unclassified" cannot enter the board at either end.
    """
    if kind not in TRANSITIONS:
        if kind in VOCABULARIES:
            raise StateRefused(
                "no_transition_table", kind, from_state, to_state,
                detail=(f"no_transition_table: {kind} has a closed list and no "
                        "transition table, so no pair is allowed"))
        raise KeyError(f"unknown transition kind {kind!r}; "
                       f"known: {list(TRANSITION_KINDS)}")
    words = VOCABULARIES[kind]
    for state in (from_state, to_state):
        if state not in words:
            raise StateRefused("unknown_state", kind, from_state, to_state,
                               detail=(f"unknown_state: {state!r} is not a "
                                       f"{kind} state; known: {list(words)}"))
    if transition_allowed(kind, from_state, to_state):
        return None
    raise StateRefused("illegal_transition", kind, from_state, to_state,
                       detail=(f"illegal_transition: {kind} {from_state} -> "
                               f"{to_state} is not in the closed table"))


# ---------------------------------------------------------------------------
# DDL. Every closed column's CHECK is generated from the vocabulary above, so
# there is one list per state and a test can walk the columns.
# ---------------------------------------------------------------------------

class Migration(NamedTuple):
    version: int
    name: str
    statements: tuple


CONTROL_VERSION = 4
TRACE_VERSION = 1


def _in(column, values):
    return "%s IN (%s)" % (column, ", ".join("'%s'" % v for v in values))


def _remote_write_results_ddl(table="remote_write_results"):
    """The result table's DDL, by name: one text for the create and a rebuild."""
    return ("""CREATE TABLE %s (
        intent_id TEXT PRIMARY KEY NOT NULL
            REFERENCES remote_write_intents(intent_id),
        outcome TEXT NOT NULL CHECK (%s),
        remote_id TEXT,
        remote_url TEXT,
        read_back TEXT,
        body_hash TEXT,
        written_at TEXT,
        confirmed_at TEXT,
        reconcile_seq INTEGER CHECK (%s)
    )""" % (table, _in("outcome", REMOTE_WRITE_OUTCOMES),
            _int_or_null("reconcile_seq")))


def _remote_write_intents_ddl(table="remote_write_intents"):
    """The intent table's DDL, by name: one text for the create and for a rebuild."""
    return ("""CREATE TABLE %s (
        intent_id TEXT PRIMARY KEY NOT NULL,
        key TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK (%s),
        state TEXT NOT NULL DEFAULT 'INTENDED' CHECK (%s),
        target TEXT NOT NULL,
        key_placement TEXT NOT NULL,
        ticket_key TEXT,
        run_id TEXT,
        body_hash TEXT NOT NULL,
        body_ref TEXT,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        CHECK (key LIKE 'bvh:%%')
    )""" % (table, _in("kind", REMOTE_WRITE_KINDS),
            _in("state", REMOTE_WRITE_STATES)))


def _nonneg(column):
    return "typeof(%s) = 'integer' AND %s >= 0" % (column, column)


def _int_or_null(column):
    return "%s IS NULL OR typeof(%s) = 'integer'" % (column, column)


def _nonneg_or_null(column):
    return "%s IS NULL OR (typeof(%s) = 'integer' AND %s >= 0)" % (
        column, column, column)


# One UTC spelling, seconds resolution, no offset and no `Z`: the column holds a
# time the harness compares as text, so it holds exactly one shape of it.
UTC_PATTERN = ("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T"
               "[0-9][0-9]:[0-9][0-9]:[0-9][0-9]")


def _utc_or_null(column):
    """One UTC spelling: the shape, the ranges, and a date that exists.

    The ranges alone let `2026-02-31` through, so the date is normalised with
    `date(x, '+0 days')` and compared with the text it came from: a day that does
    not exist comes back as the next month's, and is refused. (SQLite's bare
    `date(x)` prints the invalid day unchanged.)
    """
    return ("%s IS NULL OR (%s GLOB '%s' AND "
            "CAST(substr(%s, 6, 2) AS INTEGER) BETWEEN 1 AND 12 AND "
            "CAST(substr(%s, 9, 2) AS INTEGER) BETWEEN 1 AND 31 AND "
            "CAST(substr(%s, 12, 2) AS INTEGER) BETWEEN 0 AND 23 AND "
            "CAST(substr(%s, 15, 2) AS INTEGER) BETWEEN 0 AND 59 AND "
            "CAST(substr(%s, 18, 2) AS INTEGER) BETWEEN 0 AND 59 AND "
            "date(substr(%s, 1, 10), '+0 days') = substr(%s, 1, 10))" % (
                column, column, UTC_PATTERN,
                column, column, column, column, column, column, column))


def _control_statements():
    s = []
    s.append("""CREATE TABLE schema_meta (
        key TEXT PRIMARY KEY NOT NULL,
        value TEXT NOT NULL
    )""")
    s.append("""CREATE TABLE missions (
        id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        revision INTEGER NOT NULL DEFAULT 0 CHECK (%s),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""" % (_in("state", MISSION_STATES), _nonneg("revision")))
    s.append("""CREATE TABLE tickets (
        key TEXT PRIMARY KEY NOT NULL,
        mission_id TEXT REFERENCES missions(id),
        title TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        revision INTEGER NOT NULL DEFAULT 0 CHECK (%s),
        plan_id TEXT,
        branch TEXT,
        pr_number INTEGER CHECK (%s),
        state_source TEXT NOT NULL DEFAULT 'ledger',
        opened_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""" % (_in("state", TICKET_STATES), _nonneg("revision"),
            _nonneg_or_null("pr_number")))
    s.append("""CREATE TABLE plans (
        id TEXT PRIMARY KEY NOT NULL,
        ticket_key TEXT NOT NULL REFERENCES tickets(key),
        locator TEXT NOT NULL,
        digest TEXT NOT NULL,
        digest_source TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        council_round_id TEXT,
        published_at TEXT,
        verified_at TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (ticket_key, digest)
    )""" % _in("state", PLAN_STATES))
    s.append("""CREATE TABLE plan_rounds (
        id TEXT PRIMARY KEY NOT NULL,
        plan_id TEXT NOT NULL REFERENCES plans(id),
        round_no INTEGER NOT NULL CHECK (%s),
        artifact_hash TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK (%s),
        reviewer_count INTEGER NOT NULL CHECK (%s),
        created_at TEXT NOT NULL,
        UNIQUE (plan_id, round_no)
    )""" % (_nonneg("round_no"), _in("verdict", COUNCIL_VERDICTS),
            _nonneg("reviewer_count")))
    s.append("""CREATE TABLE runs (
        id TEXT PRIMARY KEY NOT NULL,
        ticket_key TEXT NOT NULL REFERENCES tickets(key),
        attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (%s),
        state TEXT NOT NULL CHECK (%s),
        revision INTEGER NOT NULL DEFAULT 0 CHECK (%s),
        lease_id TEXT,
        session_id TEXT,
        started_at TEXT,
        ended_at TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (ticket_key, attempt_no)
    )""" % (_nonneg("attempt_no"), _in("state", RUN_STATES),
            _nonneg("revision")))
    s.append("""CREATE TABLE attempts (
        id TEXT PRIMARY KEY NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs(id),
        seq INTEGER NOT NULL CHECK (%s),
        state TEXT NOT NULL CHECK (%s),
        revision INTEGER NOT NULL DEFAULT 0 CHECK (%s),
        reason TEXT,
        usage_id TEXT,
        at TEXT NOT NULL,
        UNIQUE (run_id, seq)
    )""" % (_nonneg("seq"), _in("state", ATTEMPT_STATES), _nonneg("revision")))
    # LED-1: unique event id (the primary key), one event per resulting
    # revision of an entity, and a state change that must carry both revisions.
    # The CHECK is written so that a NULL cannot slip through it (SQLite passes a
    # CHECK whose expression is NULL): a state event without both revisions is
    # refused, a creation is revision 0 and may sit at revision 0 or 1, and a
    # later change is exactly the next revision (B1, F2).
    s.append("""CREATE TABLE events (
        id TEXT PRIMARY KEY NOT NULL,
        seq INTEGER NOT NULL UNIQUE CHECK (%s),
        at TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (%s),
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        actor TEXT,
        actor_role TEXT,
        ticket_key TEXT,
        run_id TEXT,
        state_from TEXT,
        state_to TEXT,
        revision_before INTEGER CHECK (%s),
        revision_after INTEGER CHECK (%s),
        evidence_hash TEXT,
        sha256 TEXT,
        register_revision INTEGER CHECK (%s),
        payload TEXT,
        prev_hash TEXT,
        chain_hash TEXT,
        CHECK ((state_from IS NULL AND state_to IS NULL
                AND (revision_before IS NULL
                     OR (revision_after IS NOT NULL
                         AND revision_after >= revision_before)))
               OR (state_from IS NULL AND state_to IS NOT NULL
                   AND revision_before IS NOT NULL AND revision_before = 0
                   AND revision_after IS NOT NULL
                   AND revision_after IN (0, 1))
               OR (state_from IS NOT NULL AND state_to IS NOT NULL
                   AND revision_before IS NOT NULL AND revision_before >= 0
                   AND revision_after IS NOT NULL
                   AND revision_after = revision_before + 1))
    )""" % (_nonneg("seq"), _in("kind", EVENT_KINDS),
            _int_or_null("revision_before"), _int_or_null("revision_after"),
            _int_or_null("register_revision")))
    s.append("""CREATE UNIQUE INDEX events_cas
        ON events(entity_type, entity_id, revision_after)
        WHERE revision_after IS NOT NULL""")
    s.append("""CREATE INDEX events_ticket ON events(ticket_key, seq)""")
    s.append("""CREATE TRIGGER events_no_update BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events_append_only'); END""")
    s.append("""CREATE TRIGGER events_no_delete BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events_append_only'); END""")
    # A2: INSERT OR REPLACE (and an UPSERT) would delete the old row and write a
    # new one, which is a rewrite of the log. The generated guards below refuse
    # any insert whose id, seq or CAS key is already there, whatever the conflict
    # clause (a bare connection does not set recursive_triggers, so the INSERT
    # guard is the one that holds there).
    # B3: an entity is created once; a second creation event is refused.
    s.append("""CREATE TRIGGER events_creation_once BEFORE INSERT ON events
        WHEN NEW.state_to IS NOT NULL AND NEW.state_from IS NULL
             AND EXISTS (SELECT 1 FROM events
                         WHERE entity_type = NEW.entity_type
                           AND entity_id = NEW.entity_id)
        BEGIN SELECT RAISE(ABORT, 'events_creation_twice'); END""")
    # LED-4: the intent row written before the remote call (carrying its
    # lifecycle state and the key the remote object will carry) and the result
    # row written after it.
    s.append(_remote_write_intents_ddl())
    s.append(_remote_write_results_ddl())
    # B5: a result is written once (its primary key is the intent id, and the
    # generated guards refuse a replace); once the intent is CONFIRMED or
    # ABANDONED, neither the intent nor its result changes again.
    s.append("""CREATE TRIGGER remote_write_result_needs_intent
        BEFORE INSERT ON remote_write_results
        WHEN (SELECT state FROM remote_write_intents
              WHERE intent_id = NEW.intent_id) IN ('CONFIRMED', 'ABANDONED')
        BEGIN SELECT RAISE(ABORT, 'remote_write_intent_closed'); END""")
    s.append("""CREATE TRIGGER remote_write_results_guard_upd
        BEFORE UPDATE ON remote_write_results
        WHEN (SELECT state FROM remote_write_intents
              WHERE intent_id = OLD.intent_id) IN ('CONFIRMED', 'ABANDONED')
        BEGIN SELECT RAISE(ABORT, 'remote_write_result_final'); END""")
    s.append("""CREATE TRIGGER remote_write_results_guard_del
        BEFORE DELETE ON remote_write_results
        WHEN (SELECT state FROM remote_write_intents
              WHERE intent_id = OLD.intent_id) IN ('CONFIRMED', 'ABANDONED')
        BEGIN SELECT RAISE(ABORT, 'remote_write_result_final'); END""")
    # LED-3: the evidence fields are NOT NULL, the receipt is for the tree the
    # governor saw, a spool request never supplies one, and only one passed
    # receipt exists per ticket, item and tree (a failed one blocks nothing).
    s.append("""CREATE TABLE receipts (
        id TEXT PRIMARY KEY NOT NULL,
        ticket_key TEXT NOT NULL REFERENCES tickets(key),
        run_id TEXT,
        acceptance_item TEXT NOT NULL,
        assignment_id TEXT NOT NULL,
        provider_kind TEXT NOT NULL CHECK (%s),
        provider_id TEXT NOT NULL,
        origin TEXT NOT NULL CHECK (%s),
        input_hash TEXT NOT NULL,
        artifact_hash TEXT NOT NULL,
        tree_hash TEXT NOT NULL,
        observed_tree_hash TEXT NOT NULL,
        terminal_status TEXT NOT NULL CHECK (%s),
        verified_tree TEXT NOT NULL,
        usage_id TEXT,
        usage_state TEXT NOT NULL CHECK (%s),
        issued_by TEXT NOT NULL,
        issued_at TEXT NOT NULL,
        evidence_hash TEXT NOT NULL,
        CHECK (tree_hash = observed_tree_hash),
        CHECK (terminal_status <> 'passed' OR verified_tree = tree_hash),
        CHECK (origin <> 'spool'),
        CHECK (usage_state <> 'reported' OR usage_id IS NOT NULL)
    )""" % (_in("provider_kind", PROVIDER_KINDS),
            _in("origin", RECEIPT_ORIGINS),
            _in("terminal_status", RECEIPT_STATUSES),
            _in("usage_state", USAGE_STATES)))
    s.append("""CREATE UNIQUE INDEX receipts_one_passed_per_tree
        ON receipts(ticket_key, acceptance_item, tree_hash)
        WHERE terminal_status = 'passed'""")
    # STO-2: a run lease holds owner id, process ids (pid plus creation time,
    # unreadable included), a run-own temp dir and an end time. One holder per
    # exclusive group while held or expired: a suite and an A/B run on one scope
    # exclude each other, a repo key is case-insensitive, and an expired lease
    # keeps its scope until it is reclaimed.
    s.append("""CREATE TABLE leases (
        id TEXT PRIMARY KEY NOT NULL,
        kind TEXT NOT NULL CHECK (%s),
        scope TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        class_name TEXT,
        tmp_dir TEXT,
        granted_at TEXT NOT NULL,
        ends_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        released_at TEXT,
        release_owner_id TEXT,
        release_reason TEXT,
        note TEXT,
        CHECK (state <> 'released'
               OR (released_at IS NOT NULL AND release_owner_id IS NOT NULL))
    )""" % (_in("kind", LEASE_KINDS), _in("state", LEASE_STATES)))
    s.append("""CREATE UNIQUE INDEX leases_one_holder ON leases (
        CASE WHEN kind IN ('suite', 'ab') THEN 'run:' || lower(scope)
             ELSE kind || ':' || lower(scope) END
    ) WHERE state IN ('held', 'expired')""")
    # A process is keyed by (lease, pid); the creation time is an attribute, so
    # an unreadable one (NULL) is storable — unreadable means held (A9).
    s.append("""CREATE TABLE lease_processes (
        lease_id TEXT NOT NULL REFERENCES leases(id),
        pid INTEGER NOT NULL CHECK (%s),
        created_at TEXT,
        role TEXT,
        PRIMARY KEY (lease_id, pid)
    )""" % _nonneg("pid"))
    s.append("""CREATE TABLE slot_leases (
        id TEXT PRIMARY KEY NOT NULL,
        lane TEXT NOT NULL,
        session_id TEXT NOT NULL,
        agent TEXT,
        lease_id TEXT REFERENCES leases(id),
        taken_at TEXT NOT NULL,
        ends_at TEXT,
        state TEXT NOT NULL CHECK (%s),
        note TEXT
    )""" % _in("state", SLOT_STATES))
    s.append("""CREATE UNIQUE INDEX slot_leases_one_per_session
        ON slot_leases(session_id) WHERE state = 'held'""")
    s.append("""CREATE TABLE cap_readings (
        id TEXT PRIMARY KEY NOT NULL,
        at TEXT NOT NULL,
        free_bytes INTEGER CHECK (%s),
        ram_bytes INTEGER CHECK (%s),
        wt_bytes INTEGER CHECK (%s),
        cache_bytes INTEGER CHECK (%s),
        session_bytes INTEGER CHECK (%s),
        provider_in_flight INTEGER CHECK (%s),
        provider_input_tokens INTEGER CHECK (%s),
        provider_credit TEXT,
        provider_source TEXT,
        incomplete INTEGER NOT NULL DEFAULT 0 CHECK (incomplete IN (0, 1))
    )""" % tuple(_int_or_null(c) for c in
                 ("free_bytes", "ram_bytes", "wt_bytes", "cache_bytes",
                  "session_bytes", "provider_in_flight",
                  "provider_input_tokens")))
    s.append("""CREATE TABLE cap_decisions (
        id TEXT PRIMARY KEY NOT NULL,
        reading_id TEXT REFERENCES cap_readings(id),
        at TEXT NOT NULL,
        cap INTEGER NOT NULL CHECK (%s),
        terms TEXT NOT NULL,
        paused INTEGER NOT NULL CHECK (paused IN (0, 1)),
        reasons TEXT NOT NULL
    )""" % _nonneg("cap"))
    # GOV-5: UNKNOWN is a state, not a zero. A row with usage_state 'unknown'
    # cannot carry a number; a 'reported' row must carry at least one, and a
    # number is a number (typeof), never a string and never negative.
    s.append("""CREATE TABLE usage (
        id TEXT PRIMARY KEY NOT NULL,
        scope TEXT NOT NULL,
        session_id TEXT,
        lane TEXT,
        model TEXT,
        route TEXT,
        input_tokens INTEGER CHECK (%s),
        output_tokens INTEGER CHECK (%s),
        credit_remaining TEXT,
        usage_state TEXT NOT NULL CHECK (%s),
        reported_at TEXT,
        source TEXT,
        observed INTEGER NOT NULL DEFAULT 1 CHECK (observed IN (0, 1)),
        CHECK (
            (usage_state = 'unknown'
             AND input_tokens IS NULL AND output_tokens IS NULL
             AND credit_remaining IS NULL AND reported_at IS NULL)
            OR
            (usage_state = 'reported' AND reported_at IS NOT NULL
             AND (input_tokens IS NOT NULL OR output_tokens IS NOT NULL
                  OR credit_remaining IS NOT NULL))
        )
    )""" % (_nonneg_or_null("input_tokens"), _nonneg_or_null("output_tokens"),
            _in("usage_state", USAGE_STATES)))
    s.append("""CREATE TABLE rulings (
        id TEXT PRIMARY KEY NOT NULL,
        kind TEXT NOT NULL CHECK (%s),
        text TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        source_id TEXT NOT NULL,
        author_kind TEXT NOT NULL CHECK (%s),
        verbatim INTEGER NOT NULL DEFAULT 0 CHECK (verbatim IN (0, 1)),
        manifest_id TEXT,
        created_at TEXT NOT NULL
    )""" % (_in("kind", RULING_KINDS), _in("author_kind", AUTHOR_KINDS)))
    # AUT-2 R21: the manifest that counts is the one blob at the repo, ref and
    # SHA the code host recorded, with the account that pushed it.
    s.append("""CREATE TABLE g0_manifest (
        id TEXT PRIMARY KEY NOT NULL,
        repo TEXT NOT NULL,
        ref TEXT NOT NULL,
        sha TEXT NOT NULL,
        pusher TEXT,
        pusher_recorded INTEGER GENERATED ALWAYS AS
            (CASE WHEN pusher IS NULL THEN 0 ELSE 1 END) STORED,
        scope_count INTEGER NOT NULL CHECK (%s),
        ruling_count INTEGER NOT NULL CHECK (%s),
        imported_at TEXT NOT NULL,
        UNIQUE (repo, ref, sha)
        CHECK (pusher_recorded IN (0, 1))
    )""" % (_nonneg("scope_count"), _nonneg("ruling_count")))
    # AUT-1/AUT-2: a grant is typed with its scope, expiry and source id; a
    # relay carries its session and sequence and is never active; a consume
    # happens once (trigger below). OUTCOME_UNKNOWN is a state (R11).
    s.append("""CREATE TABLE grants (
        id TEXT PRIMARY KEY NOT NULL,
        ruling_id TEXT REFERENCES rulings(id),
        scope TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        source_id TEXT NOT NULL,
        source_kind TEXT NOT NULL CHECK (%s),
        manifest_id TEXT REFERENCES g0_manifest(id),
        relay_session TEXT,
        relay_seq INTEGER CHECK (%s),
        ruling_claimed TEXT,
        expires_at TEXT,
        created_at TEXT NOT NULL,
        revoked_at TEXT,
        consumed_at TEXT CHECK (%s),
        consumed_event_id TEXT,
        action_id TEXT,
        CHECK (source_kind <> 'relay'
               OR (relay_session IS NOT NULL AND relay_seq IS NOT NULL)),
        CHECK (source_kind <> 'relay' OR state <> 'active'),
        CHECK (source_kind <> 'g0_manifest' OR manifest_id IS NOT NULL),
        CHECK (%s)
    )""" % (_in("state", GRANT_STATES), _in("source_kind", SOURCE_KINDS),
            _int_or_null("relay_seq"), _utc_or_null("consumed_at"),
            _utc_or_null("expires_at")))
    s.append("""CREATE UNIQUE INDEX grants_one_live
        ON grants(scope, source_id) WHERE state = 'active'""")
    # F8: a row cannot be inserted already consumed; consuming needs an active
    # grant that has not passed its expiry; a revoked or expired grant cannot go
    # back to active; the consume fields are written once.
    s.append("""CREATE TRIGGER grants_not_inserted_consumed
        BEFORE INSERT ON grants
        WHEN NEW.consumed_at IS NOT NULL
        BEGIN SELECT RAISE(ABORT, 'grant_inserted_consumed'); END""")
    s.append("""CREATE TRIGGER grants_no_consume_when_not_active
        BEFORE UPDATE OF consumed_at ON grants
        WHEN NEW.consumed_at IS NOT NULL AND OLD.consumed_at IS NULL
             AND NEW.state <> 'active'
        BEGIN SELECT RAISE(ABORT, 'grant_not_active'); END""")
    s.append("""CREATE TRIGGER grants_no_consume_when_past_expiry
        BEFORE UPDATE OF consumed_at ON grants
        WHEN NEW.consumed_at IS NOT NULL AND OLD.consumed_at IS NULL
             AND OLD.expires_at IS NOT NULL AND NEW.consumed_at > OLD.expires_at
        BEGIN SELECT RAISE(ABORT, 'grant_expired'); END""")
    # The state table, enforced on every pair (GRANT_TRANSITIONS is the same
    # table in Python). OUTCOME_UNKNOWN is entered only from `active` and
    # resolves only back to it (or to a revocation), so a revoked grant has no
    # route to usable — not directly, not through OUTCOME_UNKNOWN.
    pairs = " OR ".join(
        "(OLD.state = '%s' AND NEW.state IN (%s))" % (
            state, ", ".join("'%s'" % target for target in targets))
        for state, targets in GRANT_TRANSITIONS.items() if targets)
    s.append("""CREATE TRIGGER grants_state_table
        BEFORE UPDATE OF state ON grants
        WHEN NEW.state IS NOT OLD.state AND NOT (%s)
        BEGIN SELECT RAISE(ABORT, 'grant_transition'); END""" % pairs)
    # One approval, one use: the scope and the source identify one act. Once a
    # grant from that source for that scope has been consumed, no other grant of
    # that pair is live or consumable, whatever the consumed one's later state
    # is — and that holds on INSERT and on every UPDATE that could produce it
    # (a state that makes a grant usable, a scope or source moved onto the pair,
    # a consumption).
    s.append("""CREATE TRIGGER grants_no_second_from_consumed_source
        BEFORE INSERT ON grants
        WHEN EXISTS (SELECT 1 FROM grants
                     WHERE scope = NEW.scope AND source_id = NEW.source_id
                       AND consumed_at IS NOT NULL)
        BEGIN SELECT RAISE(ABORT, 'grant_source_consumed'); END""")
    s.append("""CREATE TRIGGER grants_one_use_per_source
        BEFORE UPDATE ON grants
        WHEN (NEW.state NOT IN ('expired', 'revoked')
              OR NEW.consumed_at IS NOT NULL)
             AND EXISTS (SELECT 1 FROM grants
                         WHERE id <> OLD.id
                           AND scope = NEW.scope
                           AND source_id = NEW.source_id
                           AND consumed_at IS NOT NULL)
        BEGIN SELECT RAISE(ABORT, 'grant_source_consumed'); END""")
    s.append("""CREATE TRIGGER grants_consumed_once
        BEFORE UPDATE OF consumed_at, consumed_event_id, action_id ON grants
        WHEN OLD.consumed_at IS NOT NULL
             AND (NEW.consumed_at IS NULL
                  OR NEW.consumed_at <> OLD.consumed_at
                  OR NEW.consumed_event_id IS NOT OLD.consumed_event_id
                  OR NEW.action_id IS NOT OLD.action_id)
        BEGIN SELECT RAISE(ABORT, 'grant_already_consumed'); END""")
    # A consumed grant keeps its scope, source and consume record; the one later
    # change it takes is a revocation (n.py: "revoke consumed" is legal).
    s.append("""CREATE TRIGGER grants_consumed_is_final
        BEFORE UPDATE ON grants
        WHEN OLD.consumed_at IS NOT NULL
             AND (NEW.consumed_at IS NOT OLD.consumed_at
                  OR NEW.consumed_event_id IS NOT OLD.consumed_event_id
                  OR NEW.action_id IS NOT OLD.action_id
                  OR NEW.scope IS NOT OLD.scope
                  OR NEW.source_id IS NOT OLD.source_id
                  OR NEW.state NOT IN ('active', 'revoked'))
        BEGIN SELECT RAISE(ABORT, 'grant_already_consumed'); END""")
    s.append("""CREATE TABLE owner_holds (
        id TEXT PRIMARY KEY NOT NULL,
        scope TEXT NOT NULL,
        reason TEXT NOT NULL,
        source_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        created_at TEXT NOT NULL,
        released_at TEXT,
        release_reason TEXT,
        released_by TEXT,
        CHECK (state <> 'released'
               OR (released_at IS NOT NULL AND release_reason IS NOT NULL))
    )""" % _in("state", HOLD_STATES))
    # AUT-1 R9: release predicates come from a closed vocabulary as typed
    # columns. There is no expression column, so a free expression has nowhere
    # to be written, and a ticket_status predicate speaks the ticket vocabulary.
    s.append("""CREATE TABLE hold_predicates (
        id TEXT PRIMARY KEY NOT NULL,
        hold_id TEXT NOT NULL REFERENCES owner_holds(id),
        seq INTEGER NOT NULL CHECK (%s),
        predicate_type TEXT NOT NULL CHECK (%s),
        ticket_key TEXT,
        ticket_state TEXT CHECK (%s),
        repo TEXT,
        pr_number INTEGER CHECK (%s),
        at_id TEXT,
        ruling_id TEXT,
        due_at TEXT,
        met_at TEXT,
        met_evidence TEXT,
        UNIQUE (hold_id, seq),
        CHECK (
            (predicate_type = 'ticket_status'
             AND ticket_key IS NOT NULL AND ticket_state IS NOT NULL)
            OR (predicate_type = 'pr_merged'
                AND repo IS NOT NULL AND pr_number IS NOT NULL)
            OR (predicate_type = 'at_green' AND at_id IS NOT NULL)
            OR (predicate_type = 'ruling_present' AND ruling_id IS NOT NULL)
            OR (predicate_type = 'time' AND due_at IS NOT NULL)
        )
    )""" % (_nonneg("seq"), _in("predicate_type", PREDICATE_TYPES),
            "ticket_state IS NULL OR " + _in("ticket_state", TICKET_STATES),
            _nonneg_or_null("pr_number")))
    s.append("""CREATE TABLE directives (
        id TEXT PRIMARY KEY NOT NULL,
        ruling_id TEXT NOT NULL REFERENCES rulings(id),
        ticket_key TEXT,
        text TEXT NOT NULL,
        written_back_at TEXT,
        written_back_comment_id TEXT,
        created_at TEXT NOT NULL
    )""")
    s.append("""CREATE TABLE relays (
        id TEXT PRIMARY KEY NOT NULL,
        session_id TEXT NOT NULL,
        session_name TEXT,
        seq INTEGER NOT NULL CHECK (%s),
        ruling_claimed TEXT NOT NULL,
        text TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (session_id, seq)
    )""" % _nonneg("seq"))
    s.append("""CREATE TABLE relay_conflicts (
        id TEXT PRIMARY KEY NOT NULL,
        ruling_claimed TEXT NOT NULL,
        relay_a TEXT NOT NULL REFERENCES relays(id),
        relay_b TEXT NOT NULL REFERENCES relays(id),
        state TEXT NOT NULL CHECK (state IN ('open', 'resolved')),
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        resolution_source_id TEXT
    )""")
    # AUT-7: candidates, the measurement and the condition state. A CLOSED row
    # names a candidate of this ruling and a discriminating measurement; where a
    # condition is set, closing it records when the condition was met and the
    # evidence. A measurement attempts a script more than once.
    s.append("""CREATE TABLE definitional_rulings (
        id TEXT PRIMARY KEY NOT NULL,
        ruling_id TEXT REFERENCES rulings(id),
        question TEXT NOT NULL,
        owner_verbatim TEXT NOT NULL,
        condition_text TEXT,
        condition_state TEXT NOT NULL CHECK (%s),
        chosen_candidate TEXT,
        measurement_id TEXT REFERENCES measurements(id),
        measurement_script_path TEXT,
        measurement_script_sha256 TEXT,
        measurement_script_commit TEXT,
        condition_met_at TEXT,
        condition_evidence TEXT,
        created_at TEXT NOT NULL,
        closed_at TEXT,
        CHECK (condition_state <> 'CLOSED'
               OR (chosen_candidate IS NOT NULL AND closed_at IS NOT NULL
                   AND measurement_id IS NOT NULL)),
        CHECK (condition_state <> 'CLOSED' OR condition_text IS NULL
               OR (condition_met_at IS NOT NULL AND condition_evidence IS NOT NULL))
    )""" % _in("condition_state", CONDITION_STATES))
    s.append("""CREATE TABLE ruling_candidates (
        id TEXT PRIMARY KEY NOT NULL,
        definitional_id TEXT NOT NULL REFERENCES definitional_rulings(id),
        candidate_key TEXT NOT NULL,
        label TEXT NOT NULL,
        UNIQUE (definitional_id, candidate_key)
    )""")
    # A closed ruling's candidates are final: no new one, no rewritten one, no
    # deleted one, and none moved into or out of it (the parent's state is a
    # second table, so these are written). The INSERT guard covers both sides of
    # a REPLACE: the ruling the new row names, and the ruling the row it would
    # overwrite belongs to.
    s.append("""CREATE TRIGGER ruling_candidates_guard_ins
        BEFORE INSERT ON ruling_candidates
        WHEN (SELECT condition_state FROM definitional_rulings
              WHERE id = NEW.definitional_id) = 'CLOSED'
          OR EXISTS (SELECT 1 FROM ruling_candidates AS old
                     JOIN definitional_rulings AS parent
                       ON parent.id = old.definitional_id
                     WHERE (old.id = NEW.id
                            OR (old.definitional_id = NEW.definitional_id
                                AND old.candidate_key = NEW.candidate_key))
                       AND parent.condition_state = 'CLOSED')
        BEGIN SELECT RAISE(ABORT, 'ruling_candidates_closed'); END""")
    s.append("""CREATE TRIGGER ruling_candidates_guard_upd
        BEFORE UPDATE ON ruling_candidates
        WHEN (SELECT condition_state FROM definitional_rulings
              WHERE id = OLD.definitional_id) = 'CLOSED'
          OR (SELECT condition_state FROM definitional_rulings
              WHERE id = NEW.definitional_id) = 'CLOSED'
          OR EXISTS (SELECT 1 FROM ruling_candidates AS other
                     JOIN definitional_rulings AS parent
                       ON parent.id = other.definitional_id
                     WHERE other.rowid <> OLD.rowid
                       AND parent.condition_state = 'CLOSED'
                       AND (other.id = NEW.id
                            OR (other.definitional_id = NEW.definitional_id
                                AND other.candidate_key = NEW.candidate_key)))
        BEGIN SELECT RAISE(ABORT, 'ruling_candidates_closed'); END""")
    s.append("""CREATE TRIGGER ruling_candidates_guard_del
        BEFORE DELETE ON ruling_candidates
        WHEN (SELECT condition_state FROM definitional_rulings
              WHERE id = OLD.definitional_id) = 'CLOSED'
        BEGIN SELECT RAISE(ABORT, 'ruling_candidates_closed'); END""")
    s.append("""CREATE TABLE measurements (
        id TEXT PRIMARY KEY NOT NULL,
        definitional_id TEXT NOT NULL REFERENCES definitional_rulings(id),
        attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (%s),
        script_path TEXT NOT NULL,
        script_sha256 TEXT NOT NULL,
        script_commit TEXT NOT NULL,
        run_by TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        results TEXT,
        discriminating INTEGER CHECK (discriminating IN (0, 1)),
        refused_reason TEXT,
        CHECK (discriminating IS NOT 1 OR refused_reason IS NULL),
        UNIQUE (definitional_id, script_sha256, attempt_no)
    )""" % _nonneg("attempt_no"))
    # A1: the same rules on INSERT and on UPDATE, and the measurement must be
    # this ruling's own and discriminating.
    for event in ("INSERT", "UPDATE"):
        s.append("""CREATE TRIGGER definitional_closed_needs_candidate_%s
        BEFORE %s ON definitional_rulings
        WHEN NEW.condition_state = 'CLOSED'
             AND NOT EXISTS (SELECT 1 FROM ruling_candidates
                             WHERE definitional_id = NEW.id
                               AND candidate_key = NEW.chosen_candidate)
        BEGIN SELECT RAISE(ABORT, 'chosen_candidate_missing'); END"""
                 % (event.lower(), event))
        s.append("""CREATE TRIGGER definitional_closed_needs_measurement_%s
        BEFORE %s ON definitional_rulings
        WHEN NEW.condition_state = 'CLOSED'
             AND ((SELECT discriminating FROM measurements
                   WHERE id = NEW.measurement_id
                     AND definitional_id = NEW.id) IS NOT 1)
        BEGIN SELECT RAISE(ABORT, 'measurement_not_discriminating'); END"""
                 % (event.lower(), event))
    # A closed ruling is final: its candidate, measurement, condition evidence
    # and time cannot be edited afterwards, and its measurement cannot be rerun
    # or re-marked under it (F9). The update and delete guards for the ruling row
    # are generated from the schema (`definitional_rulings_guard_*`).
    s.append("""CREATE TRIGGER measurements_guard_ins
        BEFORE INSERT ON measurements
        WHEN (SELECT condition_state FROM definitional_rulings
              WHERE id = NEW.definitional_id) = 'CLOSED'
          OR EXISTS (SELECT 1 FROM measurements AS old
                     JOIN definitional_rulings AS parent
                       ON parent.id = old.definitional_id
                     WHERE (old.id = NEW.id
                            OR (old.definitional_id = NEW.definitional_id
                                AND old.script_sha256 = NEW.script_sha256
                                AND old.attempt_no = NEW.attempt_no))
                       AND parent.condition_state = 'CLOSED')
        BEGIN SELECT RAISE(ABORT, 'measurement_final'); END""")
    s.append("""CREATE TRIGGER measurements_final_when_ruling_closed
        BEFORE UPDATE ON measurements
        WHEN (SELECT condition_state FROM definitional_rulings
              WHERE id = OLD.definitional_id) = 'CLOSED'
          OR (SELECT condition_state FROM definitional_rulings
              WHERE id = NEW.definitional_id) = 'CLOSED'
          OR EXISTS (SELECT 1 FROM measurements AS other
                     JOIN definitional_rulings AS parent
                       ON parent.id = other.definitional_id
                     WHERE other.rowid <> OLD.rowid
                       AND parent.condition_state = 'CLOSED'
                       AND (other.id = NEW.id
                            OR (other.definitional_id = NEW.definitional_id
                                AND other.script_sha256 = NEW.script_sha256
                                AND other.attempt_no = NEW.attempt_no)))
        BEGIN SELECT RAISE(ABORT, 'measurement_final'); END""")
    s.append("""CREATE TRIGGER measurements_no_delete_when_ruling_closed
        BEFORE DELETE ON measurements
        WHEN (SELECT condition_state FROM definitional_rulings
              WHERE id = OLD.definitional_id) = 'CLOSED'
        BEGIN SELECT RAISE(ABORT, 'measurement_final'); END""")
    s.append("""CREATE TABLE sessions (
        sid TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        lane TEXT,
        sprint TEXT,
        host_instance_id TEXT,
        host_session_id TEXT,
        agent_id TEXT,
        parent_sid TEXT REFERENCES sessions(sid),
        lease_id TEXT,
        bootstrap_line INTEGER CHECK (%s),
        imported_at TEXT,
        read_back TEXT,
        lease_state TEXT CHECK (lease_state IS NULL
                                OR lease_state IN ('held', 'released',
                                                   'expired', 'reclaimed')),
        resume_issued_hash TEXT,
        resume_issued_at TEXT,
        state TEXT NOT NULL DEFAULT 'imported' CHECK (%s)
    )""" % (_int_or_null("bootstrap_line"), _in("state", SESSION_STATES)))
    s.append("""CREATE INDEX sessions_by_name ON sessions(sprint, name)""")
    s.append("""CREATE TABLE session_counts (
        sid TEXT NOT NULL REFERENCES sessions(sid),
        at TEXT NOT NULL,
        owner_messages INTEGER NOT NULL CHECK (%s),
        governor_prompts INTEGER NOT NULL CHECK (%s),
        unattributed INTEGER NOT NULL CHECK (%s),
        mismatch INTEGER NOT NULL CHECK (mismatch IN (0, 1)),
        oracle_source TEXT NOT NULL,
        PRIMARY KEY (sid, at)
    )""" % tuple(_nonneg(c) for c in
                 ("owner_messages", "governor_prompts", "unattributed")))
    s.append("""CREATE TABLE host_log_copies (
        id TEXT PRIMARY KEY NOT NULL,
        sid TEXT NOT NULL REFERENCES sessions(sid),
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        bytes INTEGER NOT NULL CHECK (%s),
        copied_at TEXT NOT NULL,
        role_counts TEXT
    )""" % _nonneg("bytes"))
    # A3: every field loopctl's installed.json and job0_run.json hold, with a
    # column of its own; the test drives loopctl and reads the real output.
    s.append("""CREATE TABLE loop_state (
        loop_id TEXT PRIMARY KEY NOT NULL,
        session_id TEXT NOT NULL,
        version INTEGER CHECK (version IS NULL OR typeof(version) = 'integer'),
        header TEXT,
        workspace TEXT,
        state_dir TEXT,
        cron_expr TEXT,
        cron_arguments TEXT,
        cadence_minutes INTEGER CHECK (%s),
        fire_budget_s INTEGER CHECK (%s),
        job0_max_age_ms INTEGER CHECK (%s),
        prompt_sha256 TEXT,
        template_sha256 TEXT,
        spec_sha256 TEXT,
        spec_hash TEXT NOT NULL,
        prompt_bytes INTEGER CHECK (%s),
        prompt_lines INTEGER CHECK (%s),
        outcomes TEXT,
        jobs TEXT,
        drift_guard_scope TEXT,
        toast_delivery TEXT,
        bound_at INTEGER CHECK (%s),
        spec_path TEXT,
        spec TEXT,
        job0_verdict TEXT CHECK (job0_verdict IS NULL
                                 OR job0_verdict IN ('ESCALATED', 'NOMINAL',
                                                     'UNKNOWN', 'LOCKED',
                                                     'DRIFT')),
        job0_reason TEXT,
        job0_summary_sha256 TEXT,
        job0_journal TEXT,
        job0_wire_bytes INTEGER CHECK (%s),
        job0_findings INTEGER CHECK (%s),
        job0_wires TEXT,
        job0_stops INTEGER CHECK (job0_stops IS NULL
                                  OR (typeof(job0_stops) = 'integer'
                                      AND job0_stops >= 0)),
        stop_keys TEXT,
        finished_at INTEGER CHECK (%s),
        state TEXT NOT NULL CHECK (%s),
        job_seq INTEGER NOT NULL DEFAULT 0 CHECK (%s),
        revision INTEGER NOT NULL DEFAULT 0 CHECK (%s),
        updated_at TEXT NOT NULL
    )""" % (_nonneg_or_null("cadence_minutes"), _nonneg_or_null("fire_budget_s"),
            _nonneg_or_null("job0_max_age_ms"), _nonneg_or_null("prompt_bytes"),
            _nonneg_or_null("prompt_lines"), _nonneg_or_null("bound_at"),
            _nonneg_or_null("job0_wire_bytes"), _nonneg_or_null("job0_findings"),
            _nonneg_or_null("finished_at"), _in("state", LOOP_STATES),
            _nonneg("job_seq"), _nonneg("revision")))
    s.append("""CREATE TABLE loop_jobs (
        loop_id TEXT NOT NULL REFERENCES loop_state(loop_id),
        job_no INTEGER NOT NULL CHECK (%s),
        name TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        outcome TEXT CHECK (outcome IS NULL
                            OR outcome IN ('ESCALATED', 'NOMINAL', 'UNKNOWN',
                                           'LOCKED', 'DRIFT')),
        reason TEXT,
        output_path TEXT,
        output_sha256 TEXT,
        at TEXT,
        PRIMARY KEY (loop_id, job_no)
    )""" % (_nonneg("job_no"), _in("state", LOOP_JOB_STATES)))
    # loopctl's delivered/cleared findings (a JSONL that moves here).
    # Delivered, toasted and cleared rows share one table; a key may be cleared
    # many times (a counted clear), so the key is not a key here (A3).
    s.append("""CREATE TABLE loop_findings (
        id TEXT PRIMARY KEY NOT NULL,
        loop_id TEXT NOT NULL REFERENCES loop_state(loop_id),
        kind TEXT NOT NULL CHECK (%s),
        key TEXT NOT NULL,
        first_seen INTEGER CHECK (%s),
        at INTEGER CHECK (%s),
        cleared_at INTEGER CHECK (%s),
        severity TEXT,
        trigger_name TEXT,
        wire TEXT,
        reason TEXT,
        cleared_by TEXT,
        clear_count INTEGER CHECK (%s),
        channel TEXT,
        toast TEXT,
        session_id TEXT,
        cwd TEXT,
        title TEXT,
        body TEXT
    )""" % (_in("kind", FINDING_KINDS), _int_or_null("first_seen"),
            _int_or_null("at"), _int_or_null("cleared_at"),
            _int_or_null("clear_count")))
    s.append("""CREATE INDEX loop_findings_key
        ON loop_findings(loop_id, kind, key)""")
    s.append("""CREATE TABLE advancement_gate (
        loop_id TEXT PRIMARY KEY NOT NULL REFERENCES loop_state(loop_id),
        stop_unresolved INTEGER NOT NULL CHECK (stop_unresolved IN (0, 1)),
        job0_stale INTEGER NOT NULL CHECK (job0_stale IN (0, 1)),
        last_decision_at TEXT NOT NULL,
        allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
        reason TEXT,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (%s)
    )""" % _nonneg("revision"))
    # A10: each journal has its own identity, so two runner roots that both
    # number from 0 fit. Every field the three files persist today has a column;
    # `payload` carries anything else. The CHECKs are named (F9: a positional
    # arg order once bound heartbeats to the wrong column).
    s.append("""CREATE TABLE journal_entries (
        id TEXT PRIMARY KEY NOT NULL,
        source TEXT NOT NULL CHECK (%(source)s),
        journal_id TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK (%(seq)s),
        at TEXT NOT NULL,
        event TEXT NOT NULL,
        task_id TEXT,
        dispatch_id TEXT,
        dispatch_seq INTEGER CHECK (%(dispatch_seq)s),
        agent TEXT,
        envelope_status TEXT CHECK (%(envelope_status)s),
        detached INTEGER CHECK (detached IS NULL OR detached IN (0, 1)),
        duration_seconds REAL CHECK (duration_seconds IS NULL
                                     OR typeof(duration_seconds) = 'real'
                                     OR typeof(duration_seconds) = 'integer'),
        heartbeats INTEGER CHECK (%(heartbeats)s),
        payload_heartbeats INTEGER CHECK (%(payload_heartbeats)s),
        payload_heartbeat_status TEXT CHECK (%(payload_heartbeat_status)s),
        payload_seq INTEGER CHECK (%(payload_seq)s),
        payload_pid INTEGER CHECK (%(payload_pid)s),
        stage TEXT,
        sub_stage TEXT,
        counters TEXT,
        payload_ts TEXT,
        beat INTEGER CHECK (%(beat)s),
        reinit INTEGER CHECK (reinit IS NULL OR reinit IN (0, 1)),
        reinit_count INTEGER CHECK (%(reinit_count)s),
        lane TEXT,
        action TEXT,
        reason TEXT,
        exit_code INTEGER CHECK (%(exit_code)s),
        for_dispatch_id TEXT,
        orphaned_dispatch_id TEXT,
        age_seconds REAL,
        timeout_s REAL CHECK (timeout_s IS NULL
                              OR (typeof(timeout_s) IN ('integer', 'real')
                                  AND timeout_s >= 0)),
        runner_pid INTEGER CHECK (%(runner_pid)s),
        child_session_id TEXT,
        child_home TEXT,
        kill_evidence TEXT,
        kill_authority TEXT,
        imported_from TEXT,
        imported_sha256 TEXT,
        payload TEXT,
        raw TEXT,
        line INTEGER CHECK (line IS NULL OR line >= 0),
        UNIQUE (source, journal_id, seq)
    )""" % {
        "source": _in("source", JOURNAL_SOURCES),
        "seq": _nonneg("seq"),
        "dispatch_seq": _int_or_null("dispatch_seq"),
        "envelope_status": ("envelope_status IS NULL OR "
                            + _in("envelope_status", ENVELOPE_STATUSES)),
        "heartbeats": _int_or_null("heartbeats"),
        "payload_heartbeats": _int_or_null("payload_heartbeats"),
        "payload_heartbeat_status": ("payload_heartbeat_status IS NULL OR "
                                     + _in("payload_heartbeat_status",
                                           PAYLOAD_STATUSES)),
        "payload_seq": _int_or_null("payload_seq"),
        "payload_pid": _int_or_null("payload_pid"),
        "beat": _int_or_null("beat"),
        "reinit_count": _int_or_null("reinit_count"),
        "exit_code": _int_or_null("exit_code"),
        "runner_pid": _int_or_null("runner_pid"),
    })
    s.append("""CREATE TABLE anchors (
        id TEXT PRIMARY KEY NOT NULL,
        at TEXT NOT NULL,
        events_seq INTEGER NOT NULL CHECK (%s),
        chain_head TEXT NOT NULL,
        posted_readback TEXT,
        poster TEXT,
        confirmed_at TEXT,
        state TEXT NOT NULL CHECK (%s),
        note TEXT
    )""" % (_nonneg("events_seq"), _in("state", ANCHOR_STATES)))
    s.append("""CREATE TABLE backups (
        id TEXT PRIMARY KEY NOT NULL,
        at TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        bytes INTEGER NOT NULL CHECK (%s),
        integrity_ok INTEGER NOT NULL CHECK (integrity_ok IN (0, 1))
    )""" % _nonneg("bytes"))
    s.append("""CREATE TABLE restore_drills (
        id TEXT PRIMARY KEY NOT NULL,
        at TEXT NOT NULL,
        backup_id TEXT REFERENCES backups(id),
        outcome TEXT NOT NULL CHECK (%s),
        notes TEXT
    )""" % _in("outcome", RESTORE_OUTCOMES))
    s.append("""CREATE TABLE ab_runs (
        id TEXT PRIMARY KEY NOT NULL,
        arm TEXT NOT NULL CHECK (%s),
        sprint TEXT,
        attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (%s),
        tree_sha TEXT NOT NULL,
        manifest_hash TEXT NOT NULL,
        started_at TEXT,
        ended_at TEXT,
        status TEXT NOT NULL CHECK (%s)
    )""" % (_in("arm", ARMS), _nonneg("attempt_no"),
            _in("status", AB_RUN_STATUSES)))
    # AB-1: a PASS or a FAIL needs both arms, in their right columns; the tree A
    # ran on, the repeated A (the noise floor), and the planted-difference check
    # are recorded; per-item results live in ab_items.
    s.append("""CREATE TABLE ab_verdicts (
        id TEXT PRIMARY KEY NOT NULL,
        sprint TEXT NOT NULL,
        a_run TEXT NOT NULL REFERENCES ab_runs(id),
        a_repeat_run TEXT REFERENCES ab_runs(id),
        b_run TEXT REFERENCES ab_runs(id),
        a_tree_sha TEXT NOT NULL,
        b_tree_sha TEXT,
        attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (%s),
        verdict TEXT NOT NULL CHECK (%s),
        planted_checked INTEGER NOT NULL DEFAULT 0 CHECK (planted_checked IN (0, 1)),
        noise_floor TEXT,
        compared_paths TEXT NOT NULL,
        declared_changes TEXT,
        created_at TEXT NOT NULL,
        CHECK (verdict NOT IN ('PASS', 'FAIL', 'NO OUTPUT CHANGE')
               OR (b_run IS NOT NULL AND b_tree_sha IS NOT NULL)),
        CHECK (verdict NOT IN ('PASS', 'NO OUTPUT CHANGE')
               OR planted_checked = 1),
        CHECK (verdict <> 'PASS' OR (a_repeat_run IS NOT NULL
                                     AND a_repeat_run <> a_run))
    )""" % (_nonneg("attempt_no"), _in("verdict", VERDICTS)))
    for event in ("INSERT", "UPDATE"):
        s.append("""CREATE TRIGGER ab_verdict_needs_right_arms_%s
        BEFORE %s ON ab_verdicts
        WHEN (SELECT arm FROM ab_runs WHERE id = NEW.a_run) IS NOT 'A'
          OR (NEW.a_repeat_run IS NOT NULL
              AND (SELECT arm FROM ab_runs WHERE id = NEW.a_repeat_run) IS NOT 'A')
          OR (NEW.b_run IS NOT NULL
              AND (SELECT arm FROM ab_runs WHERE id = NEW.b_run) IS NOT 'B')
        BEGIN SELECT RAISE(ABORT, 'ab_arm_mismatch'); END"""
                 % (event.lower(), event))
        s.append("""CREATE TRIGGER ab_verdict_tree_matches_run_%s
        BEFORE %s ON ab_verdicts
        WHEN (SELECT tree_sha FROM ab_runs WHERE id = NEW.a_run) IS NOT NEW.a_tree_sha
          OR (NEW.b_run IS NOT NULL
              AND (SELECT tree_sha FROM ab_runs WHERE id = NEW.b_run) IS NOT NEW.b_tree_sha)
        BEGIN SELECT RAISE(ABORT, 'ab_tree_mismatch'); END"""
                 % (event.lower(), event))
    s.append("""CREATE TABLE ab_items (
        id TEXT PRIMARY KEY NOT NULL,
        verdict_id TEXT NOT NULL REFERENCES ab_verdicts(id),
        path TEXT NOT NULL,
        result TEXT NOT NULL CHECK (%s),
        detail TEXT,
        UNIQUE (verdict_id, path)
    )""" % _in("result", AB_ITEM_RESULTS))
    s.append("""CREATE TABLE waivers (
        id TEXT PRIMARY KEY NOT NULL,
        verdict_id TEXT NOT NULL REFERENCES ab_verdicts(id),
        item TEXT NOT NULL,
        owner_source_id TEXT NOT NULL,
        text TEXT NOT NULL,
        created_at TEXT NOT NULL,
        transferable INTEGER NOT NULL DEFAULT 0 CHECK (transferable = 0)
    )""")
    s.append("""CREATE TABLE incidents (
        id TEXT PRIMARY KEY NOT NULL,
        lane TEXT NOT NULL,
        session TEXT,
        target TEXT NOT NULL,
        rules TEXT NOT NULL,
        status TEXT NOT NULL CHECK (%s),
        opened_at TEXT NOT NULL,
        opened_by TEXT,
        closed_at TEXT,
        close_record TEXT,
        close_source_id TEXT,
        close_channel TEXT,
        CHECK (status <> 'closed'
               OR (closed_at IS NOT NULL AND close_record IS NOT NULL
                   AND close_source_id IS NOT NULL))
    )""" % _in("status", INCIDENT_STATUS))
    # S1b's store holds one target for two lanes; both import and both stay
    # blocked, so the lane is part of the key.
    s.append("""CREATE UNIQUE INDEX incidents_one_open_per_lane_target
        ON incidents(lane, target) WHERE status = 'open'""")
    # An open incident's lane and target are its identity; a closed one is not
    # reopened by an edit (that is a new incident with its own record).
    s.append("""CREATE TRIGGER incidents_guard_del_open
        BEFORE DELETE ON incidents
        WHEN OLD.status = 'open'
        BEGIN SELECT RAISE(ABORT, 'incident_open'); END""")
    s.append("""CREATE TRIGGER incidents_guard_del_closed
        BEFORE DELETE ON incidents
        WHEN OLD.status = 'closed'
        BEGIN SELECT RAISE(ABORT, 'incident_closed'); END""")
    s.append("""CREATE TRIGGER incidents_open_identity_is_final
        BEFORE UPDATE ON incidents
        WHEN OLD.status = 'open'
             AND (NEW.lane IS NOT OLD.lane OR NEW.target IS NOT OLD.target)
        BEGIN SELECT RAISE(ABORT, 'incident_open_identity'); END""")
    s.append("""CREATE TABLE incident_imports (
        id TEXT PRIMARY KEY NOT NULL,
        at TEXT NOT NULL,
        source TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT,
        imported INTEGER NOT NULL CHECK (%s),
        skipped INTEGER NOT NULL CHECK (%s),
        merged INTEGER NOT NULL DEFAULT 0 CHECK (%s),
        note TEXT
    )""" % (_nonneg("imported"), _nonneg("skipped"), _nonneg("merged")))
    s.append("""CREATE TABLE spool_requests (
        request_id TEXT NOT NULL,
        sid TEXT NOT NULL,
        verb TEXT NOT NULL,
        register_revision INTEGER NOT NULL CHECK (%s),
        ticket_key TEXT,
        resume_hash TEXT,
        received_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK (%s),
        answer TEXT,
        PRIMARY KEY (sid, request_id)
    )""" % (_nonneg("register_revision"), _in("state", SPOOL_STATES)))
    s.append("""CREATE TABLE locks (
        name TEXT PRIMARY KEY NOT NULL,
        holder TEXT NOT NULL,
        acquired_at TEXT NOT NULL,
        released_at TEXT,
        note TEXT
    )""")
    s.append("""CREATE TABLE snapshots (
        tick INTEGER PRIMARY KEY NOT NULL CHECK (%s),
        tick_at TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL
    )""" % _nonneg("tick"))
    return tuple(s)


def _trace_statements():
    s = []
    s.append("""CREATE TABLE schema_meta (
        key TEXT PRIMARY KEY NOT NULL,
        value TEXT NOT NULL
    )""")
    # LED-6: every owner input, mid-turn steering included, with its message id,
    # timestamp and turn position; attribution is a closed list because under
    # one login a message that matches no recorded prompt id is unattributed.
    # R20: a message an evidence pass did not read is listed with its reason.
    s.append("""CREATE TABLE owner_messages (
        message_id TEXT PRIMARY KEY NOT NULL,
        session_id TEXT NOT NULL,
        at TEXT NOT NULL,
        turn_position INTEGER CHECK (%s),
        text_hash TEXT NOT NULL,
        prompt_id TEXT,
        attribution TEXT NOT NULL CHECK (%s),
        lane TEXT,
        source TEXT NOT NULL,
        unread_reason TEXT
    )""" % (_int_or_null("turn_position"), _in("attribution", ATTRIBUTIONS)))
    s.append("""CREATE INDEX owner_messages_session ON owner_messages(session_id, at)""")
    s.append("""CREATE INDEX owner_messages_prompt ON owner_messages(prompt_id)""")
    s.append("""CREATE TABLE governor_prompts (
        prompt_id TEXT PRIMARY KEY NOT NULL,
        session_id TEXT NOT NULL,
        at TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('prompt', 'steer'))
    )""")
    s.append("""CREATE TABLE turns (
        turn_id TEXT PRIMARY KEY NOT NULL,
        session_id TEXT NOT NULL,
        agent_id TEXT,
        opened_at TEXT,
        closed_at TEXT,
        outcome TEXT CHECK (%s),
        steps INTEGER CHECK (%s)
    )""" % ("outcome IS NULL OR " + _in("outcome", TURN_OUTCOMES),
            _int_or_null("steps")))
    s.append("""CREATE TABLE host_events (
        seq INTEGER PRIMARY KEY NOT NULL CHECK (%s),
        at TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (%s),
        message_id TEXT,
        payload_hash TEXT NOT NULL,
        ref TEXT
    )""" % (_nonneg("seq"), _in("kind", HOST_EVENT_KINDS)))
    return tuple(s)


_INITIAL_TRACE = _trace_statements()

# ---------------------------------------------------------------------------
# B1: the rewrite guards, derived from the schema itself.
#
# A row that must not be rewritten is protected on every path a writer can take.
# Two layers, because a pragma is per connection:
#
#   1. `_connect` (and `_configure`) set `PRAGMA recursive_triggers=ON`, so the
#      DELETE that `INSERT OR REPLACE` performs fires the table's DELETE trigger;
#   2. a BEFORE INSERT trigger refuses a conflict on **every** unique key of the
#      table — primary key, UNIQUE constraints and unique indexes, partial ones
#      included — so a bare `sqlite3.connect` cannot replace a final row either.
#
# The keys are read from the DDL, so a new unique key on a guarded table gets its
# guard without a second edit, and a test walks the same PRAGMA to prove it.
# ---------------------------------------------------------------------------

# table -> the predicate over the existing row (insert) or the OLD row (update,
# delete), per path. A missing path means "no generated trigger there" (the rule
# is a hand-written trigger whose condition spans two tables). "1" means every
# row. The insert predicate is evaluated inside `SELECT 1 FROM <table> WHERE …`
# and the other two in the trigger's WHEN clause, so only the insert one may use
# bare column names.
GUARDS = {
    "events": {"insert": "1", "update": "1", "delete": "1",
               "code": "events_append_only"},
    "grants": {"insert": "consumed_at IS NOT NULL OR state IN ('revoked', "
                         "'expired', 'OUTCOME_UNKNOWN')",
               "delete": "OLD.consumed_at IS NOT NULL",
               "code": "grant_already_consumed"},
    "receipts": {"insert": "terminal_status = 'passed'",
                 "update": "OLD.terminal_status = 'passed'",
                 "delete": "OLD.terminal_status = 'passed'",
                 "code": "receipt_already_passed"},
    "remote_write_intents": {"insert": "state IN ('CONFIRMED', 'ABANDONED')",
                             "update": "OLD.state IN ('CONFIRMED', 'ABANDONED')",
                             "delete": "OLD.state IN ('CONFIRMED', 'ABANDONED')",
                             "code": "remote_write_intent_final"},
    "remote_write_results": {"insert": "1",
                             "code": "remote_write_result_exists"},
    "waivers": {"insert": "1", "update": "1", "delete": "1",
                "code": "waiver_exists"},
    "anchors": {"insert": "1",
                "update": "OLD.state IN ('confirmed', 'withheld')",
                "delete": "OLD.state IN ('confirmed', 'withheld')",
                "code": "anchor_exists"},
    "leases": {"insert": "state IN ('held', 'expired')",
               "update": "OLD.state IN ('released', 'reclaimed')",
               "delete": "OLD.state IN ('held', 'expired')",
               "code": "lease_held", "update_code": "lease_final"},
    "incidents": {"insert": "status = 'open'",
                  "update": "OLD.status = 'closed'",
                  # a collision deletes the row it lands on, and neither an open
                  # nor a closed incident may be deleted, so any existing row
                  "key": "1",
                  "code": "incident_open", "update_code": "incident_closed"},
    "definitional_rulings": {"insert": "condition_state = 'CLOSED'",
                             "update": "OLD.condition_state = 'CLOSED'",
                             "delete": "OLD.condition_state = 'CLOSED'",
                             "code": "definitional_closed"},
    "ab_verdicts": {"insert": "1", "update": "1", "delete": "1",
                    "code": "ab_verdict_final"},
    "ab_items": {"insert": "1", "update": "1", "delete": "1",
                 "code": "ab_item_final"},
}


def _table_columns(mem, table):
    return [row[1] for row in mem.execute("PRAGMA table_info(%r)" % table
                                          ).fetchall()]


def _new_qualified(where, columns):
    """A partial index's WHERE, evaluated against the NEW row.

    A unique index with a WHERE holds only the rows the predicate admits, so a
    conflict exists only when **both** rows are admitted. The predicate is
    text over column names, and every column is prefixed with `NEW.` here (the
    columns come from the table, so a name inside a quoted literal is not
    touched: it does not equal a column name).
    """
    text = where
    for column in sorted(columns, key=len, reverse=True):
        text = re.sub(r"(?<![A-Za-z0-9_.])%s(?![A-Za-z0-9_])"
                      % re.escape(column), "NEW." + column, text)
    return text


def _unique_keys(statements, mem=None):
    """{table: [(index name, [columns], index WHERE, NEW-side WHERE)]}.

    The fourth element is the index's partial predicate written against NEW
    (`_new_qualified`); it is empty for a full unique index. An expression index
    reports no column name; it is listed with `None` in its column list so a
    caller can see that it cannot build a NEW row from it.
    """
    own = mem is None
    if own:
        mem = sqlite3.connect(":memory:", isolation_level=None)
    try:
        mem.execute("PRAGMA foreign_keys=OFF")
        for statement in statements:
            mem.execute(statement)
        tables = [row[0] for row in mem.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")]
        out = {}
        for table in tables:
            columns_of_table = _table_columns(mem, table)
            keys = []
            for index in mem.execute("PRAGMA index_list(%r)" % table).fetchall():
                if not index[2]:
                    continue
                name = index[1]
                columns = [row[2] for row in mem.execute(
                    "PRAGMA index_info(%r)" % name).fetchall()]
                sql = mem.execute("SELECT sql FROM sqlite_master WHERE "
                                  "type='index' AND name=?", (name,)).fetchone()
                where = ""
                if sql and sql[0]:
                    match = re.search(r"\bWHERE\b(.+)$", sql[0], re.S | re.I)
                    if match:
                        where = match.group(1).strip()
                keys.append((name, columns, where,
                             _new_qualified(where, columns_of_table) if where
                             else ""))
            out[table] = keys
        return out
    finally:
        if own:
            mem.close()


def _key_predicate(policy):
    """The rows an implicit DELETE must not take, as bare SQL for a subquery.

    `UPDATE OR REPLACE` deletes the row it collides with, so what has to be
    refused is a collision with a row the DELETE guard protects — not only with
    one the INSERT guard would protect (a closed incident, for instance).
    """
    if policy.get("key"):
        return policy["key"]
    insert = policy.get("insert")
    if insert == "1":
        return "1"
    delete = policy.get("delete")
    if not delete:
        return insert
    return delete.replace("OLD.", "")


def _guard_statements(statements):
    """The generated guards for every guarded table, one trigger per key/path."""
    out = []
    keys = _unique_keys(statements)
    for table in sorted(GUARDS):
        if table not in keys:
            continue
        policy = GUARDS[table]
        for path in ("insert", "update", "delete"):
            predicate = policy.get(path)
            if not predicate:
                continue
            code = policy.get(path + "_code") or policy["code"]
            if path == "insert":
                for number, (_name, columns, where, new_where) in enumerate(
                        keys[table], 1):
                    if not columns or any(column is None for column in columns):
                        # an expression index: guarded by a hand-written
                        # trigger (leases' one holder per scope is the only one)
                        continue
                    matches = ["%s = NEW.%s" % (column, column)
                               for column in columns]
                    if where:
                        matches.append("(%s)" % where)
                    # the row the insert would overwrite must be one no guard
                    # lets a DELETE take, not only one the INSERT guard names
                    matches.append("((%s) OR (%s))"
                                   % (predicate, _key_predicate(policy)))
                    # and the NEW row must be one the partial index holds, or
                    # there is no conflict at all (a closed incident beside an
                    # open one, a failed receipt beside a passed one)
                    out.append("""CREATE TRIGGER %s_guard_ins_%d
        BEFORE INSERT ON %s
        WHEN %sEXISTS (SELECT 1 FROM %s WHERE %s)
        BEGIN SELECT RAISE(ABORT, '%s'); END"""
                               % (table, number, table,
                                  "(%s) AND " % new_where if new_where else "",
                                  table, " AND ".join(matches), code))
            else:
                event = "UPDATE" if path == "update" else "DELETE"
                out.append("""CREATE TRIGGER %s_guard_%s
        BEFORE %s ON %s
        WHEN %s
        BEGIN SELECT RAISE(ABORT, '%s'); END"""
                           % (table, "upd" if path == "update" else "del",
                              event, table, predicate, code))
        # `UPDATE OR REPLACE` deletes the row whose key it collides with. On the
        # shipped connection the DELETE trigger catches that; on a bare one the
        # DELETE does not fire, so each key also refuses an UPDATE that would
        # land on a guarded row.
        if policy.get("insert"):
            for number, (_name, columns, where, new_where) in enumerate(
                    keys[table], 1):
                if not columns or any(column is None for column in columns):
                    continue
                matches = ["%s = NEW.%s" % (column, column)
                           for column in columns]
                if where:
                    matches.append("(%s)" % where)
                matches.append("rowid <> OLD.rowid")
                matches.append("(%s)" % _key_predicate(policy))
                # the same cause as above, on the UPDATE side: a row that
                # leaves the partial index (a pending sibling revoked, an
                # aborted receipt re-marked) does not collide with it
                out.append("""CREATE TRIGGER %s_guard_upd_key_%d
        BEFORE UPDATE ON %s
        WHEN %sEXISTS (SELECT 1 FROM %s WHERE %s)
        BEGIN SELECT RAISE(ABORT, '%s'); END"""
                           % (table, number, table,
                              "(%s) AND " % new_where if new_where else "",
                              table, " AND ".join(matches),
                              policy["update_code"]
                              if policy.get("update_code") else code))
    return out


def _guard_handwritten():
    """The guards whose condition spans a row and its neighbour, or an expression.

    The lease holder is a unique key over an expression (`CASE WHEN kind IN
    ('suite', 'ab') …`), which a trigger cannot rebuild from NEW columns, so
    both the INSERT and the UPDATE forms are written out to match the index
    exactly — the UPDATE one is what `UPDATE OR REPLACE` needs on a connection
    where recursive triggers are off.
    """
    holder = ("(CASE WHEN kind IN ('suite', 'ab') THEN 'run:' || lower(scope) "
              "ELSE kind || ':' || lower(scope) END)")
    new_holder = ("(CASE WHEN NEW.kind IN ('suite', 'ab') "
                  "THEN 'run:' || lower(NEW.scope) "
                  "ELSE NEW.kind || ':' || lower(NEW.scope) END)")
    return ["""CREATE TRIGGER leases_one_holder
        BEFORE INSERT ON leases
        WHEN NEW.state IN ('held', 'expired')
             AND EXISTS (
                 SELECT 1 FROM leases
                 WHERE state IN ('held', 'expired')
                   AND %s = %s)
        BEGIN SELECT RAISE(ABORT, 'lease_held'); END""" % (holder, new_holder),
            """CREATE TRIGGER leases_guard_upd_holder
        BEFORE UPDATE ON leases
        WHEN NEW.state IN ('held', 'expired')
             AND EXISTS (
                 SELECT 1 FROM leases
                 WHERE state IN ('held', 'expired') AND rowid <> OLD.rowid
                   AND %s = %s)
        BEGIN SELECT RAISE(ABORT, 'lease_held'); END""" % (holder, new_holder)]


_BASE_CONTROL = _control_statements()
_INITIAL_CONTROL = (_BASE_CONTROL + tuple(_guard_statements(_BASE_CONTROL))
                    + tuple(_guard_handwritten()))

# GOV-5, S2-IF-5: a keyed usage report is deduplicated by (scope, report_key),
# and a correction names the row it corrects instead of rewriting it. The row
# itself is append-only: a usage row is a measurement, and a measurement is
# never edited. The guards are triggers because the index and the foreign key
# are only as strong as the connection that opens the file: on a bare
# `sqlite3.connect` the DELETE of a REPLACE does not fire, so the INSERT and
# UPDATE forms refuse the collision themselves.
_USAGE_KEYS = (
    "ALTER TABLE usage ADD COLUMN report_key TEXT",
    "ALTER TABLE usage ADD COLUMN corrects_usage_id TEXT REFERENCES usage(id)",
    """CREATE UNIQUE INDEX usage_one_report
        ON usage(scope, report_key) WHERE report_key IS NOT NULL""",
    """CREATE TRIGGER usage_no_update
        BEFORE UPDATE ON usage
        BEGIN SELECT RAISE(ABORT, 'usage_immutable'); END""",
    """CREATE TRIGGER usage_no_delete
        BEFORE DELETE ON usage
        BEGIN SELECT RAISE(ABORT, 'usage_immutable'); END""",
    """CREATE TRIGGER usage_no_replace
        BEFORE INSERT ON usage
        WHEN EXISTS (SELECT 1 FROM usage WHERE id = NEW.id)
        BEGIN SELECT RAISE(ABORT, 'usage_immutable'); END""",
    """CREATE TRIGGER usage_no_reused_report_key
        BEFORE INSERT ON usage
        WHEN NEW.report_key IS NOT NULL
             AND EXISTS (SELECT 1 FROM usage WHERE scope = NEW.scope
                         AND report_key = NEW.report_key)
        BEGIN SELECT RAISE(ABORT, 'usage_key_reused'); END""",
    """CREATE TRIGGER usage_correction_exists
        BEFORE INSERT ON usage
        WHEN NEW.corrects_usage_id IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM usage
                             WHERE id = NEW.corrects_usage_id)
        BEGIN SELECT RAISE(ABORT, 'usage_correction_missing'); END""",
)

def objects_naming(table, migrations=None):
    """The statements that describe one table, in the migrations' order.

    The table's own DDL first, then its indexes and triggers. A migration that
    **rebuilds** a table (create `<t>_new`, copy, drop, rename) drops those
    objects with the table, so it re-runs the rest of this tuple after the
    rename; `state_schema.objects_naming(t)[1:]` is that tail. A rebuild
    migration re-runs the same statements, so each statement is listed **once**:
    the tuple is the set of objects that describe the table, not the order their
    text happens to appear in.
    """
    migrations = tuple(migrations if migrations is not None
                      else CONTROL_MIGRATIONS)
    named = re.compile(r"(?:^|\s)ON\s+[\"`\[]?%s[\"`\]]?\s*[\s(]"
                       % re.escape(table), re.I)
    table_ddl = re.compile(r"CREATE\s+TABLE\s+[\"`\[]?%s[\"`\]]?\s*\("
                           % re.escape(table), re.I)
    # a later migration may *add* to the table instead of recreating it; the
    # ALTER is part of what the table is, in the order the migrations run it
    altered = re.compile(r"ALTER\s+TABLE\s+[\"`\[]?%s[\"`\]]?\s"
                         % re.escape(table), re.I)
    out = []
    seen = set()
    for migration in migrations:
        for statement in migration.statements:
            if not (table_ddl.search(statement) or named.search(statement)
                    or altered.search(statement)):
                continue
            if statement in seen:
                continue
            seen.add(statement)
            out.append(statement)
    return tuple(out)


# The write's own expectation, stored with the intent (review2 W1): the version
# it stands on and the state or value digest it means to set. A resend reads them
# from the row, so nobody re-reads the version for a retry and nobody can hand in
# a different one for the same key.
_INTENT_EXPECTATIONS = (
    "ALTER TABLE remote_write_intents ADD COLUMN expected_version TEXT",
    "ALTER TABLE remote_write_intents ADD COLUMN intended_value TEXT",
)

_INITIAL = (Migration(1, "initial", _INITIAL_CONTROL),)


def _drop_triggers(statements):
    """`DROP TRIGGER` for the triggers these statements create, by name."""
    out = []
    for statement in statements:
        match = re.search(r"CREATE\s+TRIGGER\s+[\"`\[]?(\w+)", statement, re.I)
        if match:
            out.append("DROP TRIGGER %s" % match.group(1))
    return out


# The result table's triggers name the intents table in their bodies, so they
# cannot outlive the swap: they are dropped before it and recreated after.
_NAMING_INTENTS = tuple(
    statement for statement in objects_naming("remote_write_results", _INITIAL)[1:]
    if "remote_write_intents" in statement)

# A closed CHECK cannot be altered, so the intent table is rebuilt the way the
# schema's own rule has it: create `<t>_new` with the new DDL, copy every row,
# drop the old table, rename the new one into its place, and re-run the objects
# that the drop took with it (`objects_naming(t)[1:]`). Foreign keys are off for
# the migration and checked before its commit; no row is lost, and a store of the
# version before is migrated by `upgrade_with_copy` or refused, never read as one
# of this version.
_FIELD_WRITES = (
    *_drop_triggers(_NAMING_INTENTS),
    # copy-first, not rename: SQLite stores the text a rename leaves, which is
    # `CREATE TABLE "remote_write_intents"` (quoted), and every reader that puts
    # the name back into the stored DDL — backup.py's rebuild, for one — works on
    # the plain text. The new table is created from the plain DDL, so a store
    # this migration touched holds the plain text like every other table.
    _remote_write_intents_ddl("remote_write_intents_seed"),
    "INSERT INTO remote_write_intents_seed (intent_id, key, kind, state, target, "
    "key_placement, ticket_key, run_id, body_hash, body_ref, created_by, "
    "created_at) SELECT intent_id, key, kind, state, target, key_placement, "
    "ticket_key, run_id, body_hash, body_ref, created_by, created_at "
    "FROM remote_write_intents",
    "DROP TABLE remote_write_intents",
    _remote_write_intents_ddl(),
    "INSERT INTO remote_write_intents (intent_id, key, kind, state, target, "
    "key_placement, ticket_key, run_id, body_hash, body_ref, created_by, "
    "created_at) SELECT intent_id, key, kind, state, target, key_placement, "
    "ticket_key, run_id, body_hash, body_ref, created_by, created_at "
    "FROM remote_write_intents_seed",
    "DROP TABLE remote_write_intents_seed",
    *objects_naming("remote_write_intents", _INITIAL)[1:],
    *_NAMING_INTENTS,
    # the results table's outcome CHECK takes the new value; copied the same way,
    # with its own triggers put back from the plain DDL
    _remote_write_results_ddl("remote_write_results_seed"),
    "INSERT INTO remote_write_results_seed (intent_id, outcome, remote_id, "
    "remote_url, read_back, body_hash, written_at, confirmed_at, reconcile_seq) "
    "SELECT intent_id, outcome, remote_id, remote_url, read_back, body_hash, "
    "written_at, confirmed_at, reconcile_seq FROM remote_write_results",
    "DROP TABLE remote_write_results",
    _remote_write_results_ddl(),
    "INSERT INTO remote_write_results (intent_id, outcome, remote_id, "
    "remote_url, read_back, body_hash, written_at, confirmed_at, reconcile_seq) "
    "SELECT intent_id, outcome, remote_id, remote_url, read_back, body_hash, "
    "written_at, confirmed_at, reconcile_seq FROM remote_write_results_seed",
    "DROP TABLE remote_write_results_seed",
    *objects_naming("remote_write_results", _INITIAL)[1:],
)

CONTROL_MIGRATIONS = (Migration(1, "initial", _INITIAL_CONTROL),
                      Migration(2, "usage keys", _USAGE_KEYS),
                      Migration(3, "field writes", _FIELD_WRITES),
                      Migration(4, "intent expectations", _INTENT_EXPECTATIONS))
TRACE_MIGRATIONS = (Migration(TRACE_VERSION, "initial", _INITIAL_TRACE),)

# What each requirement needs from the store. A caller that cannot find one of
# these in an existing file refuses; it never reads the file as empty.
REQUIRED_TABLES = {
    "led-1": ("schema_meta", "missions", "tickets", "runs", "attempts",
              "events", "plans", "plan_rounds", "anchors", "backups",
              "restore_drills"),
    "led-2": ("spool_requests", "sessions"),
    "led-3": ("receipts",),
    "led-4": ("remote_write_intents", "remote_write_results"),
    "led-6": ("sessions", "session_counts", "host_log_copies"),
    "sto-2": ("leases", "lease_processes", "slot_leases"),
    "gov-5": ("usage",),
    "gov-6": ("cap_readings", "cap_decisions", "slot_leases"),
    "aut-1": ("grants", "rulings", "owner_holds", "hold_predicates"),
    "aut-2": ("grants", "relays", "relay_conflicts", "rulings", "g0_manifest"),
    "aut-3": ("directives",),
    "aut-7": ("definitional_rulings", "ruling_candidates", "measurements"),
    "sto-4": ("incidents", "incident_imports"),
    "ab-1": ("ab_runs", "ab_verdicts", "ab_items", "waivers"),
    "loop": ("loop_state", "loop_jobs", "loop_findings", "advancement_gate",
             "journal_entries"),
    "spool": ("spool_requests", "locks", "snapshots"),
}
TRACE_REQUIRED_TABLES = {
    "led-6": ("owner_messages", "governor_prompts", "turns", "host_events"),
}

ALL_CONTROL_TABLES = tuple(sorted({name for tables in REQUIRED_TABLES.values()
                                   for name in tables}))
ALL_TRACE_TABLES = tuple(sorted({name for tables in TRACE_REQUIRED_TABLES.values()
                                 for name in tables}))

# A10: the fields the three files persist today, by journal event. The test
# walks this map against journal_entries' columns and against the source files.
JOURNAL_FIELDS = {
    "runner": ("decision", "task_init", "dispatch_open", "dispatch_finished",
               "dispatch_progress", "dispatch_heartbeat",
               "dispatch_termination_requested", "dispatch_ack",
               "dispatch_orphaned", "journal_line_unparseable"),
    "fields": ("task_id", "dispatch_id", "dispatch_seq", "agent",
               "envelope_status", "detached", "duration_seconds", "heartbeats",
               "payload_heartbeats", "payload_heartbeat_status", "payload_seq",
               "payload_pid", "stage", "sub_stage", "counters", "payload_ts",
               "beat", "reinit", "reinit_count", "lane", "action", "reason",
               "exit_code", "for_dispatch_id", "orphaned_dispatch_id",
               "age_seconds", "timeout_s", "runner_pid", "child_session_id",
               "child_home", "kill_evidence", "kill_authority"),
}

INCIDENTS_SOURCE_KEY = "incidents_source"
BUSY_TIMEOUT_MS = 5000
CREATE_WAIT_SECONDS = 2.0
_WS = re.compile(r"\s+")
_GOLDEN = {}


class SchemaRefused(RuntimeError):
    """A store that cannot be opened as this schema. Never opens as empty."""

    def __init__(self, code, path=None, detail=None):
        self.code = code
        self.path = str(path) if path is not None else None
        self.detail = detail
        super().__init__(f"{code}: {self.path or ''} {detail or ''}".strip())


class IncidentsUnmigrated(RuntimeError):
    """The incident store has not been moved into control.db yet."""

    def __init__(self, source, detail=None):
        self.source = source
        self.detail = detail
        super().__init__(f"incidents_unmigrated: source={source!r} "
                         f"{detail or ''}".strip())


def _now(at=None):
    return str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")


# ---------------------------------------------------------------------------
# Opening. Inspect first, configure afterwards: a refused file keeps its bytes.
# ---------------------------------------------------------------------------

def _connect(path):
    """A connection with no journal switch yet (the inspection phase).

    `recursive_triggers` is on for every connection this module opens: an
    `INSERT OR REPLACE` deletes the conflicting row, and SQLite fires a DELETE
    trigger for that delete only when recursive triggers are enabled. With it
    on, a guarded row (a consumed grant, a passed receipt, an event) is protected
    from REPLACE by the same trigger that protects it from a plain DELETE.
    """
    conn = sqlite3.connect(str(path), isolation_level=None,
                           timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA recursive_triggers=ON")
    except sqlite3.DatabaseError:
        pass
    return conn


def _configure(conn, path=None):
    """The storage contract's pragmas, set only once the file is accepted.

    A file the login cannot write (a read-only volume, a locked file) refuses
    here with a typed error rather than a raw sqlite exception (A17).
    """
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA recursive_triggers=ON")
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    except sqlite3.DatabaseError as exc:
        raise SchemaRefused("store_unreadable", path,
                            f"the file cannot be configured for writing: "
                            f"{type(exc).__name__}: {exc}") from None
    return conn


def _table_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return sorted(row[0] for row in rows)


def table_names(conn):
    return _table_names(conn)


def _read_version(conn):
    """The schema version, None for an empty file; refuses an unknown shape."""
    tables = _table_names(conn)
    if not tables:
        return None
    if "schema_meta" not in tables:
        raise SchemaRefused("schema_unknown", detail=(
            "a database with tables but no schema_meta is not a harness store: "
            f"{tables[:6]}"))
    row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'"
                       ).fetchone()
    if row is None:
        raise SchemaRefused("schema_unknown",
                            detail="schema_meta holds no schema_version")
    try:
        return int(row[0])
    except (TypeError, ValueError):
        raise SchemaRefused("schema_unknown",
                            detail=f"schema_version {row[0]!r} is not an integer")


def _open_readonly(path):
    """(connection, made_a_copy) that cannot write the original.

    B8: a refused file keeps its bytes *and* its `-wal`. A read-only URI open
    does not touch either; when a leftover `-wal` cannot be read that way (the
    `-shm` is missing), the file and its sidecars are copied beside the temp
    directory and the copy is inspected, so the original is never opened for
    writing.
    """
    path = Path(path)
    conn = None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                               isolation_level=None, timeout=1.0)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn, None
    except sqlite3.DatabaseError:
        # a file that is not a database: the handle this open already made is
        # closed before the copy is inspected, so no read-only connection
        # outlives the refusal (a caller that keeps the refusal would keep it)
        if conn is not None:
            conn.close()
    temporary = Path(tempfile.mkdtemp(prefix="bvh-inspect-"))
    copy = temporary / path.name
    shutil.copyfile(path, copy)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            shutil.copyfile(sidecar, Path(str(copy) + suffix))
    conn = _connect(copy)
    return conn, temporary


def _inspect(path, migrations, expected_tables, wanted_version):
    """Open the file without writing and answer the version, or refuse."""
    conn, temporary = _open_readonly(path)
    try:
        version = _read_version(conn)
    except sqlite3.DatabaseError as exc:
        conn.close()
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    except Exception:
        conn.close()
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)
        raise
    if version is None:
        conn.close()
        return None
    if temporary is not None:
        conn.close()
        shutil.rmtree(temporary, ignore_errors=True)
        conn = None
    if version > wanted_version:
        if conn is not None:
            conn.close()
        raise SchemaRefused("schema_newer", path, (
            f"file version {version} > code version {wanted_version}; a governor "
            "of another version must not start"))
    if version < wanted_version:
        if conn is not None:
            conn.close()
        raise SchemaRefused("upgrade_required", path, (
            f"file version {version} < code version {wanted_version}; migrate a "
            "copy (upgrade_with_copy) and switch after a completed tick"))
    if conn is None:
        # the version was read from a copy; the caller opens the real file
        # read-write now that it is known to be this schema's
        conn = _connect(path)
        try:
            if expected_tables:
                require_tables(conn, expected_tables)
            verify_schema(conn, migrations)
            verify(conn)
        except Exception:
            conn.close()
            raise
        return conn
    try:
        if expected_tables:
            require_tables(conn, expected_tables)
        verify_schema(conn, migrations)
        verify(conn)
    except Exception:
        conn.close()
        raise
    conn.close()
    conn = _connect(path)
    return conn


def version_of(path):
    """The schema version on disk; None for a path that does not exist."""
    path = Path(path)
    if not path.exists():
        return None
    if path.is_dir():
        raise SchemaRefused("store_unreadable", path, "a directory is not a store")
    if path.stat().st_size == 0:
        raise SchemaRefused("store_unreadable", path,
                            "a zero-byte file is not a store")
    conn, temporary = _open_readonly(path)
    try:
        return _read_version(conn)
    except sqlite3.DatabaseError as exc:
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    finally:
        conn.close()
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)


def _ensure_parent(path):
    parent = Path(path).parent
    if not parent.is_dir():
        parent.mkdir(parents=True, exist_ok=True)


def apply_migrations(conn, migrations, markers=None):
    """Apply the pending migrations and their markers in one transaction."""
    applied = []
    current = _read_version(conn)
    if current is None:
        current = 0
    pending = [m for m in sorted(migrations, key=lambda m: m.version)
               if m.version > current]
    if not pending and not markers:
        return applied
    conn.execute("BEGIN IMMEDIATE")
    try:
        for migration in pending:
            for statement in migration.statements:
                conn.execute(statement)
            applied.append(migration.name)
        target = pending[-1].version if pending else current
        # A table's DDL may legitimately rebuild a referenced table; foreign
        # keys are off here (see _migrating) and checked before the commit.
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(target),))
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('migrated_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_now(),))
        for key, value in (markers or {}).items():
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return applied


def _expected_tables_for(migrations):
    if migrations == CONTROL_MIGRATIONS:
        return ALL_CONTROL_TABLES
    if migrations == TRACE_MIGRATIONS:
        return ALL_TRACE_TABLES
    return None


def _create(conn, migrations, markers, at):
    """Create the schema in one transaction; foreign keys off, checked after."""
    conn.execute("PRAGMA foreign_keys=OFF")
    apply_migrations(conn, migrations, markers=markers)
    conn.execute("PRAGMA foreign_keys=ON")
    problems = list(conn.execute("PRAGMA foreign_key_check").fetchall())
    if problems:
        raise SchemaRefused("schema_incomplete",
                            detail=f"foreign key violations after create: {problems}")
    verify_schema(conn, migrations)


def _wait_for_store(path, seconds=CREATE_WAIT_SECONDS):
    """Wait while another creator fills a file it has just made.

    A file without a schema is either one someone touched (refused) or one a
    concurrent first open has claimed and not yet written (waited for). The
    wait is bounded; when it ends the file is still not a store and refuses.
    """
    deadline = time.monotonic() + float(seconds)
    while True:
        try:
            conn = _connect(path)
        except sqlite3.DatabaseError:
            conn = None
        if conn is not None:
            try:
                if _read_version(conn) is not None:
                    return True
            except sqlite3.DatabaseError:
                pass
            finally:
                conn.close()
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def open_control(path, create=False, migrations=None, at=None, markers=None,
                 expected_tables=None, retries=0):
    """Open the control store. Creation is explicit; everything else refuses.

    `create=True` creates a store only at a path that does not exist, or at one
    a concurrent creator has claimed and not yet written (the call waits for it
    rather than calling a healthy store unreadable). A zero-byte file that stays
    zero-byte is `store_unreadable`, with or without `create`.
    """
    path = Path(path)
    migrations = tuple(migrations or CONTROL_MIGRATIONS)
    target = max(m.version for m in migrations)
    if expected_tables is None:
        expected_tables = _expected_tables_for(migrations)
    if markers is None:
        markers = {INCIDENTS_SOURCE_KEY: "unmigrated"}

    if path.exists():
        if path.is_dir():
            raise SchemaRefused("store_unreadable", path,
                                "a directory is not a store")
        if path.stat().st_size == 0:
            if not create or not _wait_for_store(path):
                raise SchemaRefused("store_unreadable", path,
                                    "a zero-byte file is not a store")
            if retries >= 4:
                raise SchemaRefused("store_unreadable", path,
                                    "a file another creator claimed never "
                                    "became a store")
            return open_control(path, create=create, migrations=migrations,
                                at=at, markers=markers,
                                expected_tables=expected_tables,
                                retries=retries + 1)
        conn = _inspect(path, migrations, expected_tables, target)
        if conn is None:
            if not create or retries >= 4 or not _wait_for_store(path):
                raise SchemaRefused("store_unreadable", path,
                                    "a file with no schema is not a store")
            return open_control(path, create=create, migrations=migrations,
                                at=at, markers=markers,
                                expected_tables=expected_tables,
                                retries=retries + 1)
        try:
            _configure(conn, path)
        except Exception:
            conn.close()
            raise
        return conn

    if not create:
        raise SchemaRefused("store_missing", path,
                            "the store does not exist and create=False")
    _ensure_parent(path)
    try:
        descriptor = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(descriptor)
        claimed = True
    except FileExistsError:
        claimed = False
    except OSError as exc:
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    if not claimed:
        if retries >= 4:
            raise SchemaRefused("store_unreadable", path,
                                "a file another creator claimed never became a "
                                "store")
        return open_control(path, create=create, migrations=migrations, at=at,
                            markers=markers, expected_tables=expected_tables,
                            retries=retries + 1)
    conn = _connect(path)
    try:
        _configure(conn, path)
        _create(conn, migrations, markers, at)
        return conn
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    except Exception:
        conn.close()
        raise


def open_trace(path, create=False, migrations=None):
    """Open (and create) the per-session trace store; creation is explicit."""
    return open_control(path, create=create,
                        migrations=migrations or TRACE_MIGRATIONS,
                        markers={}, expected_tables=ALL_TRACE_TABLES)


def require_tables(conn, names):
    """Refuse a store missing any of `names`; returns the found names."""
    have = set(_table_names(conn))
    missing = sorted(set(names) - have)
    if missing:
        raise SchemaRefused("schema_incomplete", detail=(
            f"missing table(s) {missing}; the store is not read as empty"))
    return sorted(set(names) & have)


def verify(conn):
    """PRAGMA integrity_check; refuse a store that fails it."""
    result = [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]
    if result != ["ok"]:
        raise SchemaRefused("integrity_failed", detail="; ".join(result[:5]))
    return True


# ---------------------------------------------------------------------------
# Schema comparison (A4): every object, not only table names.
# ---------------------------------------------------------------------------

_WS = re.compile(r"\s+")


def normalise_sql(sql):
    """The one spelling two equal statements share.

    Whitespace is collapsed and case is folded: sqlite rewrites the leading
    `CREATE TABLE <name>` of a statement it stores (a lower-case statement comes
    back upper-case), and no identifier in this schema relies on case.
    """
    if sql is None:
        return ""
    text = _WS.sub(" ", str(sql)).strip().rstrip(";").casefold()
    # `ALTER TABLE … RENAME TO …` rewrites the table's own DDL in sqlite_master
    # with the name quoted; our identifiers never need quoting, so the quotes
    # are not part of the statement (item 5: a rebuilt table compares equal).
    return text.replace('"', "")


def _statements_digest(statements):
    digest = hashlib.sha256()
    for statement in statements:
        digest.update(statement.encode("utf-8"))
        digest.update(b"|")
    return digest.hexdigest()


def expected_signature(migrations=None):
    """{(type, name): normalised SQL} that the migrations actually produce.

    Built by applying the migrations to an empty in-memory database, so a
    migration that rebuilds a table (create, copy, drop, rename) is compared on
    its result and not on its intermediate statements.
    """
    migrations = tuple(migrations or CONTROL_MIGRATIONS)
    # The content, not the count: a statement edited in place has the same
    # number of statements and a different schema (item 6).
    key = tuple((m.version, m.name, _statements_digest(m.statements))
                for m in migrations)
    if key in _GOLDEN:
        return dict(_GOLDEN[key])
    mem = sqlite3.connect(":memory:", isolation_level=None)
    mem.row_factory = sqlite3.Row
    try:
        mem.execute("PRAGMA foreign_keys=OFF")
        for migration in migrations:
            for statement in migration.statements:
                mem.execute(statement)
        rows = mem.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' "
            "AND type IN ('table','index','trigger')").fetchall()
        found = {(row["type"], row["name"]): normalise_sql(row["sql"])
                 for row in rows}
    finally:
        mem.close()
    _GOLDEN[key] = found
    return dict(found)


def schema_signature(conn):
    """{(type, name): normalised SQL} the file actually holds."""
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' AND type IN ('table','index','trigger')"
    ).fetchall()
    return {(row["type"], row["name"]): normalise_sql(row["sql"]) for row in rows}


def verify_schema(conn, migrations=None):
    """Compare every object with the migrations; any difference refuses."""
    expected = expected_signature(migrations)
    actual = schema_signature(conn)
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(key for key in set(expected) & set(actual)
                     if expected[key] != actual[key])
    if missing or extra or changed:
        raise SchemaRefused("schema_incomplete", detail=(
            "the store is not the schema these migrations produce: "
            f"missing={missing[:6]} extra={extra[:6]} changed={changed[:6]}"))
    return True


class UpgradeResult(NamedTuple):
    old_path: str
    new_path: str
    version_from: int
    version_to: int
    applied: tuple


def upgrade_with_copy(path, migrations=None, suffix=None):
    """Migrate a copy and leave the original byte-identical (LED-1 R24)."""
    path = Path(path)
    migrations = tuple(migrations or CONTROL_MIGRATIONS)
    target = max(m.version for m in migrations)
    if not path.exists():
        raise SchemaRefused("store_missing", path, "nothing to upgrade")
    if path.stat().st_size == 0:
        raise SchemaRefused("store_unreadable", path,
                            "a zero-byte file is not a store")
    try:
        source = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.DatabaseError as exc:
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    try:
        try:
            version_from = _read_version(source)
        except sqlite3.DatabaseError as exc:
            raise SchemaRefused("store_unreadable", path,
                                f"{type(exc).__name__}: {exc}") from None
        if version_from is None:
            raise SchemaRefused("store_missing", path, "no schema to upgrade")
        if version_from >= target:
            return UpgradeResult(str(path), str(path), version_from,
                                 version_from, ())
        _ensure_parent(path)
        copy = path.with_name(path.stem + (suffix or ".upgrade-" + uuid.uuid4().hex[:8])
                              + path.suffix)
        dest = sqlite3.connect(str(copy), isolation_level=None)
        try:
            source.backup(dest)
        except sqlite3.DatabaseError as exc:
            raise SchemaRefused("store_unreadable", path,
                                f"{type(exc).__name__}: {exc}") from None
        finally:
            dest.close()
    finally:
        source.close()

    conn = _connect(copy)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        applied = apply_migrations(conn, migrations)
        conn.execute("PRAGMA foreign_keys=ON")
        problems = list(conn.execute("PRAGMA foreign_key_check").fetchall())
        if problems:
            raise SchemaRefused("migration_failed", path,
                                f"foreign key violations: {problems[:3]}")
        verify(conn)
        verify_schema(conn, migrations)
        version_to = _read_version(conn)
        if version_to != target:
            raise SchemaRefused("migration_incomplete", copy,
                                f"version {version_to} != {target}")
    except Exception as exc:
        conn.close()
        try:
            copy.unlink()
        except OSError:
            pass
        if isinstance(exc, SchemaRefused):
            raise
        raise SchemaRefused("migration_failed", path,
                            f"{type(exc).__name__}: {exc}; the original is "
                            "unchanged") from None
    conn.close()
    return UpgradeResult(str(path), str(copy), version_from, target, tuple(applied))


def incidents_source(conn):
    """The recorded incident source; an unknown value refuses."""
    row = conn.execute("SELECT value FROM schema_meta WHERE key=?",
                       (INCIDENTS_SOURCE_KEY,)).fetchone()
    if row is None:
        raise IncidentsUnmigrated("missing", "no incidents_source marker")
    value = row[0]
    if value not in INCIDENT_SOURCES:
        raise IncidentsUnmigrated(value, f"not one of {list(INCIDENT_SOURCES)}")
    return value


def set_incidents_source(conn, value):
    if value not in INCIDENT_SOURCES:
        raise IncidentsUnmigrated(value, f"not one of {list(INCIDENT_SOURCES)}")
    conn.execute("INSERT INTO schema_meta(key, value) VALUES(?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (INCIDENTS_SOURCE_KEY, value))
    return value


def require_incidents_source(conn, value="control.db"):
    """Refuse unless the incident store in `control.db` is the one in force."""
    source = incidents_source(conn)
    if source != value:
        raise IncidentsUnmigrated(source, (
            f"the store in force is {value!r}; a reader must not fall back to "
            "the JSON file, which may have been deleted"))
    return source


def schema_summary():
    """The schema's own inventory, for the freeze and for `doctor`."""
    return {
        "control_version": CONTROL_VERSION,
        "trace_version": TRACE_VERSION,
        "control_tables": sorted(name for kind, name in
                                 expected_signature(CONTROL_MIGRATIONS)
                                 if kind == "table"),
        "trace_tables": sorted(name for kind, name in
                               expected_signature(TRACE_MIGRATIONS)
                               if kind == "table"),
        "vocabularies": {key: list(words) for key, words in VOCABULARIES.items()},
        "transitions": {key: {state: list(targets) for state, targets in table.items()}
                        for key, table in TRANSITIONS.items()},
    }


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="control.db / trace.db schema")
    parser.add_argument("--version", metavar="PATH", help="print the schema version")
    parser.add_argument("--tables", metavar="PATH", help="print the table names")
    parser.add_argument("--upgrade", metavar="PATH",
                        help="migrate a copy; print the result as JSON")
    parser.add_argument("--incidents-source", metavar="PATH",
                        help="print the recorded incident source")
    parser.add_argument("--summary", action="store_true",
                        help="print the schema inventory as JSON")
    args = parser.parse_args(argv)

    if args.summary:
        print(json.dumps(schema_summary(), indent=2))
        return 0
    if args.version:
        print(json.dumps({"path": args.version,
                          "version": version_of(args.version)}))
        return 0
    if args.tables:
        conn = open_control(args.tables)
        try:
            print(json.dumps(_table_names(conn), indent=2))
        finally:
            conn.close()
        return 0
    if args.upgrade:
        result = upgrade_with_copy(args.upgrade)
        print(json.dumps(result._asdict(), indent=2))
        return 0
    if args.incidents_source:
        conn = open_control(args.incidents_source)
        try:
            print(incidents_source(conn))
        finally:
            conn.close()
        return 0
    parser.error("nothing to do: pass one of --version/--tables/--upgrade/"
                 "--incidents-source/--summary")
    return 2


if __name__ == "__main__":
    sys.exit(main())
