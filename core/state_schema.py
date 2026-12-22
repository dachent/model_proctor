#!/usr/bin/env python3
"""state_schema — the `control.db` and `trace.db` schema and state vocabulary.

One store for transitions (LED-1): tickets, runs, attempts and events, with a
revision compare-and-swap and unique event ids; before/after rows for every
remote write keyed `bvh:<intent id>` (LED-4); receipts with the #121 evidence
fields (LED-3); leases, slot leases and the single remote-write lease (STO-2,
GOV-6); the ruling/grant register with owner holds and typed release predicates
(AUT-1) and definitional rulings with candidates, a measurement and a condition
state (AUT-7); owner input (LED-6); usage with UNKNOWN distinct from 0 (GOV-5);
incidents; plans and their digests; sessions imported from the bootstrap file;
anchors, backups and restore drills; the `model_proctor` loop state, advancement
gate and journal entries; and the A/B verdict and waiver record.

The schema is versioned. A file written by a newer code version, a file of an
unknown shape and a file that cannot be read all **refuse**: none of them is
ever opened as an empty store (CTL-2, plan 3.4). A migration runs on a copy
(LED-1 R24): the original stays byte-identical until the caller switches, and a
failed migration leaves it that way.

Every list here is closed. A state, a predicate or a verdict that is not on a
list is refused by name; nothing invents a value beside it (R10: "unclassified"
and "unverified" are not end states, and are not states at all).

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import shutil
import sqlite3
import sys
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

# #121 ticket states (LED-1 R6) plus the plan states PLN-1..5 needs. A plan is
# published and read back before coding (PLN-3), so CODING is reachable only
# from PLAN_VERIFIED; a material plan change during coding pauses the lane and
# re-verifies (PLN-5), which is CODING -> PLAN_VERIFIED.
TICKET_STATES = ("PLAN_DRAFT", "PLAN_PUBLISHED", "PLAN_VERIFIED", "CODING",
                 "VERIFY", "REVIEW", "INTEGRATE", "DONE")
TICKET_TRANSITIONS = {
    "PLAN_DRAFT": ("PLAN_PUBLISHED", "PLAN_VERIFIED"),
    "PLAN_PUBLISHED": ("PLAN_VERIFIED", "PLAN_DRAFT"),
    "PLAN_VERIFIED": ("CODING", "PLAN_DRAFT"),
    "CODING": ("VERIFY", "PLAN_VERIFIED"),
    "VERIFY": ("REVIEW", "CODING"),
    "REVIEW": ("INTEGRATE", "CODING"),
    "INTEGRATE": ("DONE", "CODING"),
    "DONE": (),
}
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

REMOTE_WRITE_KINDS = ("comment", "plan_publish", "pr_open", "pr_merge",
                      "status_write", "anchor_post", "custody_export", "page")
REMOTE_WRITE_OUTCOMES = ("LANDED", "NOT_FOUND", "OUTCOME_UNKNOWN", "REFUSED")
LEASE_KINDS = ("suite", "ab", "session")
LEASE_STATES = ("held", "released", "expired", "reclaimed")
SLOT_STATES = ("held", "released", "reclaimed")
GRANT_STATES = ("pending", "active", "expired", "revoked")
SOURCE_KINDS = ("owner_comment", "pr_comment", "g0_manifest", "relay",
                "user_message")
HOLD_STATES = ("held", "released")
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
DELIVERY_STATES = ("written", "read_back", "mismatch", "unknown")
RULING_KINDS = ("directive", "grant", "hold", "hold_release", "scope",
                "definitional", "owner_rule")
AUTHOR_KINDS = ("owner", "relay", "harness")
PLAN_STATES = ("DRAFT", "PUBLISHED", "VERIFIED", "SUPERSEDED")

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
    "delivery": DELIVERY_STATES,
    "ruling": RULING_KINDS,
    "author": AUTHOR_KINDS,
    "plan": PLAN_STATES,
}

TRANSITIONS = {
    "mission": MISSION_TRANSITIONS,
    "ticket": TICKET_TRANSITIONS,
    "run": RUN_TRANSITIONS,
    "attempt": ATTEMPT_TRANSITIONS,
    "remote_write": REMOTE_WRITE_TRANSITIONS,
}
TRANSITION_KINDS = tuple(TRANSITIONS)
TERMINAL = {
    "mission": MISSION_TERMINAL,
    "ticket": TICKET_TERMINAL,
    "run": MISSION_TERMINAL,
    "attempt": ("COMPLETE", "FAILED", "CANCELLED"),
    "remote_write": ("CONFIRMED", "ABANDONED"),
}
# LED-1: every change, same-state edits included, is a compare-and-swap on the
# entity's revision. These are the kinds that carry one.
CAS_KINDS = ("mission", "ticket", "run", "attempt")
# Kinds guarded by a rule stronger than a revision column, named so that no
# lifecycle is left with neither. remote_write: the result row's primary key is
# the intent id, so a second result for one intent cannot be written at all.
GUARDED_WITHOUT_CAS = {"remote_write": "one result row per intent (primary key)"}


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
    """True for a listed transition and for a same-state CAS edit."""
    if kind not in TRANSITIONS:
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
# Schema. One migration today (the interfaces are frozen before wave 2 writes
# anything); a wave-2 column that is missing is a change note, not a second
# schema. A later version appends a Migration and nothing else changes.
# ---------------------------------------------------------------------------

class Migration(NamedTuple):
    version: int
    name: str
    statements: tuple


CONTROL_VERSION = 1
TRACE_VERSION = 1

_INITIAL_CONTROL = (
    """CREATE TABLE schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE missions (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        state TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE tickets (
        key TEXT PRIMARY KEY,
        mission_id TEXT REFERENCES missions(id),
        title TEXT NOT NULL,
        state TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
        plan_id TEXT,
        branch TEXT,
        pr_number INTEGER,
        state_source TEXT NOT NULL DEFAULT 'ledger',
        opened_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE plans (
        id TEXT PRIMARY KEY,
        ticket_key TEXT NOT NULL REFERENCES tickets(key),
        locator TEXT NOT NULL,
        digest TEXT NOT NULL,
        digest_source TEXT NOT NULL,
        state TEXT NOT NULL,
        council_round_id TEXT,
        published_at TEXT,
        verified_at TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (ticket_key, digest)
    )""",
    """CREATE TABLE plan_rounds (
        id TEXT PRIMARY KEY,
        plan_id TEXT NOT NULL REFERENCES plans(id),
        round_no INTEGER NOT NULL,
        artifact_hash TEXT NOT NULL,
        verdict TEXT NOT NULL,
        reviewer_count INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (plan_id, round_no)
    )""",
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        ticket_key TEXT NOT NULL REFERENCES tickets(key),
        attempt_no INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
        lease_id TEXT,
        session_id TEXT,
        started_at TEXT,
        ended_at TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (ticket_key, attempt_no)
    )""",
    """CREATE TABLE attempts (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id),
        seq INTEGER NOT NULL,
        state TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
        reason TEXT,
        usage_id TEXT,
        at TEXT NOT NULL,
        UNIQUE (run_id, seq)
    )""",
    # LED-1: unique event id (the primary key) and one event per resulting
    # revision of an entity (the CAS index below). A second event claiming the
    # same revision cannot be inserted, so a writer's CAS cannot be half done.
    """CREATE TABLE events (
        id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL UNIQUE,
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        actor TEXT,
        actor_role TEXT,
        ticket_key TEXT,
        run_id TEXT,
        state_from TEXT,
        state_to TEXT,
        revision_before INTEGER,
        revision_after INTEGER,
        evidence_hash TEXT,
        sha256 TEXT,
        register_revision INTEGER,
        payload TEXT,
        prev_hash TEXT,
        chain_hash TEXT
    )""",
    """CREATE UNIQUE INDEX events_cas
        ON events(entity_type, entity_id, revision_after)
        WHERE revision_after IS NOT NULL""",
    """CREATE INDEX events_ticket ON events(ticket_key, seq)""",
    # LED-4: the intent row written before the remote call and the result row
    # written after it. The key the remote object carries is `bvh:<intent id>`,
    # so a crash is settled by looking the key up, never by writing again.
    """CREATE TABLE remote_write_intents (
        intent_id TEXT PRIMARY KEY,
        key TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL,
        target TEXT NOT NULL,
        key_placement TEXT NOT NULL,
        ticket_key TEXT,
        run_id TEXT,
        body_hash TEXT NOT NULL,
        body_ref TEXT,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        CHECK (key LIKE 'bvh:%')
    )""",
    """CREATE TABLE remote_write_results (
        intent_id TEXT PRIMARY KEY REFERENCES remote_write_intents(intent_id),
        outcome TEXT NOT NULL,
        remote_id TEXT,
        remote_url TEXT,
        read_back TEXT,
        body_hash TEXT,
        written_at TEXT,
        confirmed_at TEXT,
        reconcile_seq INTEGER,
        CHECK (outcome IN ('LANDED', 'NOT_FOUND', 'OUTCOME_UNKNOWN', 'REFUSED'))
    )""",
    # LED-3: the evidence fields are NOT NULL: a receipt missing one cannot be
    # stored, so "missing" is a refusal at the schema and not a later check.
    # One ticket and one acceptance item per row: a 17-ticket receipt has no
    # shape to be written in.
    """CREATE TABLE receipts (
        id TEXT PRIMARY KEY,
        ticket_key TEXT NOT NULL REFERENCES tickets(key),
        run_id TEXT,
        acceptance_item TEXT NOT NULL,
        assignment_id TEXT NOT NULL,
        provider_kind TEXT NOT NULL CHECK (provider_kind IN ('session', 'task', 'command')),
        provider_id TEXT NOT NULL,
        input_hash TEXT NOT NULL,
        artifact_hash TEXT NOT NULL,
        tree_hash TEXT NOT NULL,
        observed_tree_hash TEXT NOT NULL,
        terminal_status TEXT NOT NULL CHECK (terminal_status IN ('passed', 'failed', 'aborted')),
        verified_tree TEXT NOT NULL,
        usage_id TEXT,
        usage_state TEXT NOT NULL CHECK (usage_state IN ('reported', 'unknown')),
        issued_by TEXT NOT NULL,
        issued_at TEXT NOT NULL,
        evidence_hash TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX receipts_one_per_tree
        ON receipts(ticket_key, acceptance_item, tree_hash)""",
    # STO-2: a run lease holds owner id, process ids (pid plus creation time)
    # and a run-own temp dir; one holder per scope while held.
    """CREATE TABLE leases (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('suite', 'ab', 'session')),
        scope TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        class_name TEXT,
        tmp_dir TEXT,
        granted_at TEXT NOT NULL,
        ends_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('held', 'released', 'expired', 'reclaimed')),
        released_at TEXT,
        release_owner_id TEXT,
        note TEXT
    )""",
    """CREATE UNIQUE INDEX leases_one_holder
        ON leases(kind, scope) WHERE state = 'held'""",
    """CREATE TABLE lease_processes (
        lease_id TEXT NOT NULL REFERENCES leases(id),
        pid INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        role TEXT,
        PRIMARY KEY (lease_id, pid, created_at)
    )""",
    """CREATE TABLE slot_leases (
        id TEXT PRIMARY KEY,
        lane TEXT NOT NULL,
        session_id TEXT NOT NULL,
        agent TEXT,
        lease_id TEXT REFERENCES leases(id),
        taken_at TEXT NOT NULL,
        ends_at TEXT,
        state TEXT NOT NULL CHECK (state IN ('held', 'released', 'reclaimed')),
        note TEXT
    )""",
    """CREATE UNIQUE INDEX slot_leases_one_per_session
        ON slot_leases(session_id) WHERE state = 'held'""",
    """CREATE TABLE remote_write_lease (
        repo TEXT PRIMARY KEY,
        holder TEXT NOT NULL,
        lease_id TEXT NOT NULL,
        taken_at TEXT NOT NULL,
        ends_at TEXT,
        state TEXT NOT NULL CHECK (state IN ('held', 'released'))
    )""",
    """CREATE TABLE cap_readings (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        free_bytes INTEGER,
        ram_bytes INTEGER,
        wt_bytes INTEGER,
        cache_bytes INTEGER,
        session_bytes INTEGER,
        provider_in_flight INTEGER,
        provider_input_tokens INTEGER,
        provider_credit TEXT,
        provider_source TEXT,
        incomplete INTEGER NOT NULL DEFAULT 0 CHECK (incomplete IN (0, 1))
    )""",
    """CREATE TABLE cap_decisions (
        id TEXT PRIMARY KEY,
        reading_id TEXT REFERENCES cap_readings(id),
        at TEXT NOT NULL,
        cap INTEGER NOT NULL,
        terms TEXT NOT NULL,
        paused INTEGER NOT NULL CHECK (paused IN (0, 1)),
        reasons TEXT NOT NULL
    )""",
    # GOV-5: UNKNOWN is a state, not a zero. A row with usage_state 'unknown'
    # cannot carry a number; a 'reported' row must carry at least one.
    """CREATE TABLE usage (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        session_id TEXT,
        lane TEXT,
        model TEXT,
        route TEXT,
        input_tokens INTEGER,
        output_tokens INTEGER,
        credit_remaining TEXT,
        usage_state TEXT NOT NULL CHECK (usage_state IN ('reported', 'unknown')),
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
    )""",
    """CREATE TABLE rulings (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('directive', 'grant', 'hold',
                                           'hold_release', 'scope',
                                           'definitional', 'owner_rule')),
        text TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        source_id TEXT NOT NULL,
        author_kind TEXT NOT NULL CHECK (author_kind IN ('owner', 'relay', 'harness')),
        verbatim INTEGER NOT NULL DEFAULT 0 CHECK (verbatim IN (0, 1)),
        created_at TEXT NOT NULL
    )""",
    # AUT-1/AUT-2: a grant is typed with its scope, expiry and source id; a
    # relay carries its session and sequence (a relay approves nothing and two
    # differing relays on one ruling hold the work). A consumed grant does not
    # pass a second action.
    """CREATE TABLE grants (
        id TEXT PRIMARY KEY,
        ruling_id TEXT REFERENCES rulings(id),
        scope TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('pending', 'active', 'expired', 'revoked')),
        source_id TEXT NOT NULL,
        source_kind TEXT NOT NULL CHECK (source_kind IN ('owner_comment', 'pr_comment',
                                                         'g0_manifest', 'relay',
                                                         'user_message')),
        relay_session TEXT,
        relay_seq INTEGER,
        ruling_claimed TEXT,
        expires_at TEXT,
        created_at TEXT NOT NULL,
        revoked_at TEXT,
        consumed_at TEXT,
        consumed_event_id TEXT,
        CHECK (source_kind <> 'relay'
               OR (relay_session IS NOT NULL AND relay_seq IS NOT NULL))
    )""",
    """CREATE UNIQUE INDEX grants_one_live
        ON grants(scope, source_id) WHERE state = 'active'""",
    """CREATE TABLE owner_holds (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        reason TEXT NOT NULL,
        source_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('held', 'released')),
        created_at TEXT NOT NULL,
        released_at TEXT,
        release_reason TEXT,
        released_by TEXT,
        CHECK (state <> 'released'
               OR (released_at IS NOT NULL AND release_reason IS NOT NULL))
    )""",
    # AUT-1 R9: release predicates come from a closed vocabulary as typed
    # columns. There is no expression column, so a free expression has nowhere
    # to be written.
    """CREATE TABLE hold_predicates (
        id TEXT PRIMARY KEY,
        hold_id TEXT NOT NULL REFERENCES owner_holds(id),
        seq INTEGER NOT NULL,
        predicate_type TEXT NOT NULL CHECK (predicate_type IN ('ticket_status',
                                                                'pr_merged',
                                                                'at_green',
                                                                'ruling_present',
                                                                'time')),
        ticket_key TEXT,
        ticket_state TEXT,
        repo TEXT,
        pr_number INTEGER,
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
    )""",
    """CREATE TABLE directives (
        id TEXT PRIMARY KEY,
        ruling_id TEXT NOT NULL REFERENCES rulings(id),
        ticket_key TEXT,
        text TEXT NOT NULL,
        written_back_at TEXT,
        written_back_comment_id TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE relays (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        session_name TEXT,
        seq INTEGER NOT NULL,
        ruling_claimed TEXT NOT NULL,
        text TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (session_id, seq)
    )""",
    """CREATE TABLE relay_conflicts (
        id TEXT PRIMARY KEY,
        ruling_claimed TEXT NOT NULL,
        relay_a TEXT NOT NULL REFERENCES relays(id),
        relay_b TEXT NOT NULL REFERENCES relays(id),
        state TEXT NOT NULL CHECK (state IN ('open', 'resolved')),
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        resolution_source_id TEXT
    )""",
    # AUT-7: candidates, the measurement and the condition state. A conditional
    # adjudication is OPEN until its condition is met; a CLOSED row must name
    # the candidate it closed on.
    """CREATE TABLE definitional_rulings (
        id TEXT PRIMARY KEY,
        ruling_id TEXT REFERENCES rulings(id),
        question TEXT NOT NULL,
        owner_verbatim TEXT NOT NULL,
        condition_text TEXT,
        condition_state TEXT NOT NULL CHECK (condition_state IN ('OPEN', 'CLOSED')),
        chosen_candidate TEXT,
        measurement_id TEXT,
        created_at TEXT NOT NULL,
        closed_at TEXT,
        CHECK (condition_state <> 'CLOSED'
               OR (chosen_candidate IS NOT NULL AND closed_at IS NOT NULL))
    )""",
    """CREATE TABLE ruling_candidates (
        id TEXT PRIMARY KEY,
        definitional_id TEXT NOT NULL REFERENCES definitional_rulings(id),
        candidate_key TEXT NOT NULL,
        label TEXT NOT NULL,
        UNIQUE (definitional_id, candidate_key)
    )""",
    """CREATE TABLE measurements (
        id TEXT PRIMARY KEY,
        definitional_id TEXT NOT NULL REFERENCES definitional_rulings(id),
        script_path TEXT NOT NULL,
        script_sha256 TEXT NOT NULL,
        script_commit TEXT NOT NULL,
        run_by TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        results TEXT,
        discriminating INTEGER CHECK (discriminating IN (0, 1)),
        refused_reason TEXT,
        CHECK (discriminating IS NOT 1 OR refused_reason IS NULL)
    )""",
    """CREATE UNIQUE INDEX measurements_once_per_script
        ON measurements(definitional_id, script_sha256)""",
    """CREATE TABLE sessions (
        sid TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        lane TEXT,
        sprint TEXT,
        host_instance_id TEXT,
        host_session_id TEXT,
        agent_id TEXT,
        parent_sid TEXT REFERENCES sessions(sid),
        lease_id TEXT,
        bootstrap_line INTEGER,
        imported_at TEXT,
        read_back TEXT,
        state TEXT NOT NULL DEFAULT 'imported'
    )""",
    """CREATE TABLE session_counts (
        sid TEXT NOT NULL REFERENCES sessions(sid),
        at TEXT NOT NULL,
        owner_messages INTEGER NOT NULL,
        governor_prompts INTEGER NOT NULL,
        unattributed INTEGER NOT NULL,
        mismatch INTEGER NOT NULL CHECK (mismatch IN (0, 1)),
        oracle_source TEXT NOT NULL,
        PRIMARY KEY (sid, at)
    )""",
    """CREATE TABLE host_log_copies (
        id TEXT PRIMARY KEY,
        sid TEXT NOT NULL REFERENCES sessions(sid),
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        bytes INTEGER NOT NULL,
        copied_at TEXT NOT NULL,
        role_counts TEXT
    )""",
    """CREATE TABLE loop_state (
        loop_id TEXT PRIMARY KEY,
        spec_hash TEXT NOT NULL,
        spec_path TEXT,
        state TEXT NOT NULL,
        job_seq INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE loop_jobs (
        loop_id TEXT NOT NULL REFERENCES loop_state(loop_id),
        job_no INTEGER NOT NULL,
        name TEXT NOT NULL,
        state TEXT NOT NULL,
        output_path TEXT,
        output_sha256 TEXT,
        at TEXT,
        PRIMARY KEY (loop_id, job_no)
    )""",
    """CREATE TABLE advancement_gate (
        loop_id TEXT PRIMARY KEY REFERENCES loop_state(loop_id),
        stop_unresolved INTEGER NOT NULL CHECK (stop_unresolved IN (0, 1)),
        job0_stale INTEGER NOT NULL CHECK (job0_stale IN (0, 1)),
        last_decision_at TEXT NOT NULL,
        reason TEXT,
        revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)
    )""",
    """CREATE TABLE journal_entries (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL CHECK (source IN ('runner', 'loop', 'gate')),
        seq INTEGER NOT NULL,
        at TEXT NOT NULL,
        event TEXT NOT NULL,
        action TEXT,
        reason TEXT,
        exit_code INTEGER,
        payload TEXT,
        imported_from TEXT,
        imported_sha256 TEXT,
        UNIQUE (source, seq)
    )""",
    """CREATE TABLE anchors (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        events_seq INTEGER NOT NULL,
        chain_head TEXT NOT NULL,
        posted_readback TEXT,
        poster TEXT,
        confirmed_at TEXT,
        state TEXT NOT NULL CHECK (state IN ('posted', 'confirmed', 'withheld', 'failed')),
        note TEXT
    )""",
    """CREATE TABLE backups (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        bytes INTEGER NOT NULL,
        integrity_ok INTEGER NOT NULL CHECK (integrity_ok IN (0, 1))
    )""",
    """CREATE TABLE restore_drills (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        backup_id TEXT REFERENCES backups(id),
        outcome TEXT NOT NULL,
        notes TEXT
    )""",
    """CREATE TABLE ab_runs (
        id TEXT PRIMARY KEY,
        arm TEXT NOT NULL CHECK (arm IN ('A', 'B')),
        sprint TEXT,
        tree_sha TEXT NOT NULL,
        manifest_hash TEXT NOT NULL,
        started_at TEXT,
        ended_at TEXT,
        status TEXT NOT NULL
    )""",
    """CREATE TABLE ab_verdicts (
        id TEXT PRIMARY KEY,
        sprint TEXT NOT NULL,
        a_run TEXT NOT NULL REFERENCES ab_runs(id),
        b_run TEXT REFERENCES ab_runs(id),
        tree_sha TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'FAIL', 'NOT_MEASURED',
                                                 'NO OUTPUT CHANGE', 'INCOMPLETE')),
        noise_floor TEXT,
        compared_paths TEXT NOT NULL,
        declared_changes TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE waivers (
        id TEXT PRIMARY KEY,
        verdict_id TEXT REFERENCES ab_verdicts(id),
        item TEXT NOT NULL,
        owner_source_id TEXT NOT NULL,
        text TEXT NOT NULL,
        created_at TEXT NOT NULL,
        transferable INTEGER NOT NULL DEFAULT 0 CHECK (transferable = 0)
    )""",
    """CREATE TABLE incidents (
        id TEXT PRIMARY KEY,
        lane TEXT NOT NULL,
        session TEXT,
        target TEXT NOT NULL,
        rules TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
        opened_at TEXT NOT NULL,
        opened_by TEXT,
        closed_at TEXT,
        close_record TEXT,
        close_source_id TEXT,
        close_channel TEXT,
        CHECK (status <> 'closed'
               OR (closed_at IS NOT NULL AND close_record IS NOT NULL
                   AND close_source_id IS NOT NULL))
    )""",
    """CREATE UNIQUE INDEX incidents_one_open_per_target
        ON incidents(target) WHERE status = 'open'""",
    """CREATE TABLE incident_imports (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        source TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT,
        imported INTEGER NOT NULL,
        skipped INTEGER NOT NULL,
        note TEXT
    )""",
    """CREATE TABLE spool_requests (
        request_id TEXT PRIMARY KEY,
        sid TEXT NOT NULL,
        verb TEXT NOT NULL,
        register_revision INTEGER NOT NULL,
        ticket_key TEXT,
        resume_hash TEXT,
        received_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('received', 'answered', 'refused', 'expired')),
        answer TEXT
    )""",
    """CREATE TABLE locks (
        name TEXT PRIMARY KEY,
        holder TEXT NOT NULL,
        acquired_at TEXT NOT NULL,
        released_at TEXT,
        note TEXT
    )""",
    """CREATE TABLE snapshots (
        tick INTEGER PRIMARY KEY,
        tick_at TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL
    )""",
)

_INITIAL_TRACE = (
    """CREATE TABLE schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    # LED-6: every owner input, mid-turn steering included, with its message id,
    # timestamp and turn position; attribution is a closed list because under
    # one login a message that matches no recorded prompt id is unattributed.
    """CREATE TABLE owner_messages (
        message_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        at TEXT NOT NULL,
        turn_position INTEGER,
        text_hash TEXT NOT NULL,
        prompt_id TEXT,
        attribution TEXT NOT NULL CHECK (attribution IN ('owner', 'unattributed',
                                                         'governor', 'relayed',
                                                         'unknown')),
        lane TEXT,
        source TEXT NOT NULL
    )""",
    """CREATE INDEX owner_messages_session ON owner_messages(session_id, at)""",
    """CREATE INDEX owner_messages_prompt ON owner_messages(prompt_id)""",
    """CREATE TABLE governor_prompts (
        prompt_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        at TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('prompt', 'steer'))
    )""",
    """CREATE TABLE turns (
        turn_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        agent_id TEXT,
        opened_at TEXT,
        closed_at TEXT,
        outcome TEXT,
        steps INTEGER
    )""",
    """CREATE TABLE host_events (
        seq INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        message_id TEXT,
        payload_hash TEXT NOT NULL,
        ref TEXT
    )""",
)

CONTROL_MIGRATIONS = (Migration(CONTROL_VERSION, "initial", _INITIAL_CONTROL),)
TRACE_MIGRATIONS = (Migration(TRACE_VERSION, "initial", _INITIAL_TRACE),)

# What each requirement needs from the store. A caller that cannot find one of
# these in an existing file refuses; it never reads the file as empty.
REQUIRED_TABLES = {
    "led-1": ("schema_meta", "missions", "tickets", "runs", "attempts",
              "events", "plans", "plan_rounds", "anchors", "backups",
              "restore_drills"),
    "led-2": ("spool_requests",),
    "led-3": ("receipts",),
    "led-4": ("remote_write_intents", "remote_write_results"),
    "led-6": ("sessions", "session_counts", "host_log_copies"),
    "sto-2": ("leases", "lease_processes", "slot_leases", "remote_write_lease"),
    "gov-5": ("usage",),
    "gov-6": ("cap_readings", "cap_decisions", "slot_leases"),
    "aut-1": ("grants", "rulings", "owner_holds", "hold_predicates"),
    "aut-2": ("grants", "relays", "relay_conflicts", "rulings"),
    "aut-3": ("directives",),
    "aut-7": ("definitional_rulings", "ruling_candidates", "measurements"),
    "sto-4": ("incidents", "incident_imports"),
    "ab-1": ("ab_runs", "ab_verdicts", "waivers"),
    "loop": ("loop_state", "loop_jobs", "advancement_gate", "journal_entries"),
    "spool": ("spool_requests", "locks", "snapshots"),
}
TRACE_REQUIRED_TABLES = {
    "led-6": ("owner_messages", "governor_prompts", "turns", "host_events"),
}

# Every table the requirements above name, as one list: an existing store that
# is missing one is not read as an empty store, it is refused (`schema_incomplete`).
ALL_CONTROL_TABLES = tuple(sorted({name for tables in REQUIRED_TABLES.values()
                                   for name in tables}))
ALL_TRACE_TABLES = tuple(sorted({name for tables in TRACE_REQUIRED_TABLES.values()
                                 for name in tables}))

INCIDENTS_SOURCE_KEY = "incidents_source"
BUSY_TIMEOUT_MS = 5000


class SchemaRefused(RuntimeError):
    """A store that cannot be opened as this schema. Never opens as empty."""

    def __init__(self, code, path=None, detail=None):
        self.code = code
        self.path = str(path) if path is not None else None
        self.detail = detail
        super().__init__(f"{code}: {self.path or ''} {detail or ''}".strip())


class IncidentsUnmigrated(RuntimeError):
    """The incident store has not been moved into control.db yet.

    Once control.db exists a reader may not fall back to a missing JSON file:
    deleting that file would then read as "no incidents" and release every
    blocked lane. The state is recorded in `schema_meta` and the reader refuses
    until the migration says it has run.
    """

    def __init__(self, source, detail=None):
        self.source = source
        self.detail = detail
        super().__init__(f"incidents_unmigrated: source={source!r} "
                         f"{detail or ''}".strip())


def _now(at=None):
    return str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")


def _connect(path):
    conn = sqlite3.connect(str(path), isolation_level=None,
                           timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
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


def version_of(path):
    """The schema version on disk; None for a file with no schema yet."""
    path = Path(path)
    if not path.exists():
        return None
    conn = _connect(path)
    try:
        return _read_version(conn)
    except sqlite3.DatabaseError as exc:
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    finally:
        conn.close()


def _ensure_parent(path):
    parent = Path(path).parent
    if not parent.is_dir():
        parent.mkdir(parents=True, exist_ok=True)


def apply_migrations(conn, migrations):
    """Apply the pending migrations in one transaction; return the names."""
    applied = []
    current = _read_version(conn)
    if current is None:
        current = 0
    pending = [m for m in sorted(migrations, key=lambda m: m.version)
               if m.version > current]
    if not pending:
        return applied
    conn.execute("BEGIN IMMEDIATE")
    try:
        for migration in pending:
            for statement in migration.statements:
                conn.execute(statement)
            applied.append(migration.name)
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(pending[-1].version),))
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('migrated_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_now(),))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return applied


def _expected_tables_for(migrations):
    """The table set a default migration run must leave behind, else None."""
    if migrations == CONTROL_MIGRATIONS:
        return ALL_CONTROL_TABLES
    if migrations == TRACE_MIGRATIONS:
        return ALL_TRACE_TABLES
    return None


def open_control(path, create=True, migrations=None, at=None, markers=None,
                 expected_tables=None):
    """Open (and create, or check) the control store. Refuses anything else.

    A file at an older version is refused with `upgrade_required`: a schema
    change runs on a copy (`upgrade_with_copy`), and the old file stays until
    the caller has completed a tick on the new one (LED-1 R24). A file at a
    newer version is refused with `schema_newer` (R11): a governor of another
    version does not start against it.

    `markers` are the `schema_meta` rows a fresh store starts with; the control
    store records its incident source as `unmigrated`, the trace store starts
    with none.
    """
    path = Path(path)
    migrations = tuple(migrations or CONTROL_MIGRATIONS)
    target = max(m.version for m in migrations)
    if expected_tables is None:
        expected_tables = _expected_tables_for(migrations)
    if markers is None:
        markers = {INCIDENTS_SOURCE_KEY: "unmigrated"}
    existed = path.exists()
    if not existed and not create:
        raise SchemaRefused("store_missing", path,
                            "the store does not exist and create=False")
    if not existed:
        _ensure_parent(path)
    try:
        conn = _connect(path)
    except sqlite3.DatabaseError as exc:
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    try:
        version = _read_version(conn)
        if version is None:
            apply_migrations(conn, migrations)
            for key, value in markers.items():
                conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES(?, ?)",
                    (key, value))
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES(?, ?)",
                ("created_at", _now(at)))
        elif version > target:
            raise SchemaRefused("schema_newer", path, (
                f"file version {version} > code version {target}; a governor of "
                "another version must not start"))
        elif version < target:
            raise SchemaRefused("upgrade_required", path, (
                f"file version {version} < code version {target}; migrate a copy "
                "(upgrade_with_copy) and switch after a completed tick"))
        if expected_tables:
            require_tables(conn, expected_tables)
        return conn
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise SchemaRefused("store_unreadable", path,
                            f"{type(exc).__name__}: {exc}") from None
    except Exception:
        conn.close()
        raise


def open_trace(path, create=True, migrations=None):
    """Open (and create) the per-session trace store."""
    return open_control(path, create=create, migrations=migrations or TRACE_MIGRATIONS,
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


class UpgradeResult(NamedTuple):
    old_path: str
    new_path: str
    version_from: int
    version_to: int
    applied: tuple


def upgrade_with_copy(path, migrations=None, suffix=None):
    """Migrate a copy and leave the original byte-identical.

    LED-1 R24: the migration runs on a copy, the old file stays, and a failed
    migration puts nothing in its place. Returns the two paths; the caller
    switches the scheduled task after the new file has completed a tick.
    """
    path = Path(path)
    migrations = tuple(migrations or CONTROL_MIGRATIONS)
    target = max(m.version for m in migrations)
    if not path.exists():
        raise SchemaRefused("store_missing", path, "nothing to upgrade")
    # A URI, not a bare path: a state root can hold a space, and the office
    # folder this harness runs under does. `as_uri()` percent-encodes it.
    source = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        version_from = _read_version(source)
        if version_from is None:
            raise SchemaRefused("store_missing", path, "no schema to upgrade")
        if version_from >= target:
            return UpgradeResult(str(path), str(path), version_from, version_from, ())
        _ensure_parent(path)
        copy = path.with_name(path.stem + (suffix or ".upgrade-" + uuid.uuid4().hex[:8])
                              + path.suffix)
        dest = sqlite3.connect(str(copy), isolation_level=None)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()

    conn = _connect(copy)
    try:
        applied = apply_migrations(conn, migrations)
        verify(conn)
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
        "control_tables": sorted(
            name for name in _table_names_of(_INITIAL_CONTROL)),
        "trace_tables": sorted(
            name for name in _table_names_of(_INITIAL_TRACE)),
        "vocabularies": {key: list(words) for key, words in VOCABULARIES.items()},
        "transitions": {key: {state: list(targets) for state, targets in table.items()}
                        for key, table in TRANSITIONS.items()},
    }


def _table_names_of(statements):
    names = []
    for statement in statements:
        words = statement.split()
        if len(words) > 2 and words[0] == "CREATE" and words[1] == "TABLE":
            names.append(words[2])
    return names


def _path_arg(parser, flag, help_text):
    parser.add_argument(flag, metavar="PATH", help=help_text)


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
        conn = open_control(args.tables, create=False)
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
        conn = open_control(args.incidents_source, create=False)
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
