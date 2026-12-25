#!/usr/bin/env python3
"""interfaces — the harness interfaces frozen at S2-IF (plan 4.3a, TRK-2).

Wave 2 and the steps after it build against this file; it is where their shape
is decided, once. Each interface has typed signatures, a closed list of refusal
codes it may raise, and a stub that **refuses every call** with
`NotImplementedRefusal` naming the package that owes it. Nothing here returns an
empty list, a false or a permissive default: a consumer that meets an
unimplemented call sees a typed refusal.

What is fixed here, and the requirement it carries:

  * `StateService` — the request and answer of 4.3a item 1. The register
    revision a request carries is the revision of **its own ticket** plus the
    standing rules (LED-2 R24): a change on ticket A does not void a request for
    ticket B, and only an older revision of the request's own ticket refuses.
  * `LeaseStore` (STO-2, GOV-6) — run leases, the worktree, the CI slot, the
    host session, the slot lease and the one remote-write lease per repo; a
    process is a Windows pid plus its creation time, and an unreadable creation
    time is expressible because unreadable means held (4.3a item 6).
  * `ReceiptStore` (LED-3) — the #121 evidence fields and the origin, so a
    spool request can ask for a receipt and never supply one.
  * `AuthorityRegister` (AUT-1, AUT-2, AUT-7) — typed rulings, grants and
    relays, a grant consumed for one named action, owner holds with closed
    release predicates, definitional rulings with a measurement.
  * `Ledger` (LED-1) — one frozen append call carrying the event and the
    expected revision, made **inside the caller's transaction**, so P03, P04,
    P07 and P12 never depend on P02's private API.
  * `TrackerAdapter` and `CodeHost` (TRK-2) — the one interface each. The
    method and argument names follow the merge train's `LocalGitHost`
    (`read_head`, `tree_of`, `open_pr`, `merge(number, expected_head=,
    expected_base=, message=)`, `read_run`) where they are sound; the writes
    carry an `intent_key` (LED-4). CFG-2's read surface is `read_settings` on
    both (the tracker's conditions, a ref's branch restrictions), and PLN-4's
    single-field write is `TrackerAdapter.set_field`. S-PLN adds the
    conformance suite and the test-only fake; this module is not a second
    version of them.
  * the CFG-1 `data_policy` field, validated by the one engine (STO-7);
  * the signatures of `init`, `reconcile` and `next` (OPS-1).

A refusal is an `InterfaceRefused` carrying the interface, the call and a code
from `CODES`, so a consumer never has to parse a message.

Stdlib only, Python 3.10.
"""
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import state_schema  # noqa: E402  (the closed vocabulary lives with the schema)

# ---------------------------------------------------------------------------
# Refusal codes. A consumer switches on the code, never on a message.
# ---------------------------------------------------------------------------

NOT_IMPLEMENTED = "not_implemented"
ARGUMENT_MISSING = "argument_missing"
REQUEST_INVALID = "request_invalid"
STALE_REVISION = "stale_revision"
DUPLICATE_EVENT = "duplicate_event"
ILLEGAL_TRANSITION = "illegal_transition"
SPOOL_UNREADABLE = "spool_unreadable"
SNAPSHOT_UNREADABLE = "snapshot_unreadable"
SNAPSHOT_STALE = "snapshot_stale"
REQUEST_ID_REUSED = "request_id_reused"
REQUEST_NOT_BOUND = "request_not_bound"
ANSWER_NOT_BOUND = "answer_not_bound"
CASE_COLLISION = "case_collision"
LOCK_HELD = "lock_held"
LEASE_HELD = "lease_held"
LEASE_NOT_HELD = "lease_not_held"
LEASE_INVALID = "lease_invalid"
LEASE_CHILD_ALIVE = "lease_child_alive"
LEASE_CHILD_UNREADABLE = "lease_child_unreadable"
RECEIPT_INCOMPLETE = "receipt_incomplete"
RECEIPT_TREE_MISMATCH = "receipt_tree_mismatch"
RECEIPT_SPOOL_SUPPLIED = "receipt_spool_supplied"
RECEIPT_ORIGIN_UNKNOWN = "receipt_origin_unknown"
# A receipt id is used once, and one ticket, item and tree has one passed
# receipt: a second `issue` for either is refused, never stored beside it.
RECEIPT_EXISTS = "receipt_exists"
HOLD_PREDICATE_REQUIRED = "hold_predicate_required"
PREDICATE_EXPRESSION = "predicate_expression_refused"
GRANT_MISSING = "grant_missing"
GRANT_EXPIRED = "grant_expired"
GRANT_CONSUMED = "grant_consumed"
GRANT_RELAY_ACTIVE = "grant_relay_active"
MEASUREMENT_UNREGISTERED = "measurement_unregistered"
MEASUREMENT_NOT_DISCRIMINATING = "measurement_not_discriminating"
MEASUREMENT_REFUSED = "measurement_refused"
ADJUDICATION_OPEN = "adjudication_open"
USAGE_UNKNOWN = "usage_unknown"
POLICY_REFUSED = "policy_refused"
ADAPTER_REFUSED = "adapter_refused"
ADAPTER_UNKNOWN = "adapter_unknown"
INTENT_KEY_REQUIRED = "intent_key_required"
KEY_LOOKUP_MISSING = "key_lookup_missing"
BASE_MOVED = "base_moved"
HEAD_MOVED = "head_moved"
BRANCH_EXISTS = "branch_exists"
BRANCH_MISSING = "branch_missing"
CHECK_REFUSED = "check_refused"
VERSION_CONFLICT = "version_conflict"
LEASE_NOT_EXPIRED = "lease_not_expired"
# P06's slot meter refuses a request above the current cap. Reserved here for
# `acquire_slot`: the cap itself belongs to the meter (step/S2-P06), so this
# step adds the code, not a parameter or a call.
CAP_EXCEEDED = "cap_exceeded"
TRANSCRIPT_NOT_APPROVAL = "transcript_is_not_an_approval"
# One code for "the worktree holds work that is not on a remote": unsaved files
# or a commit on no remote-tracking branch. Reserved here for the worktree close
# that S2-P05 ships in its own PR (step/S2-P05-B): this step adds the code and
# the rule, not the call, so no frozen signature moved for it.
LEASE_UNSAVED = "lease_unsaved"
SCHEMA_REFUSED = "schema_refused"
INCIDENTS_UNMIGRATED = "incidents_unmigrated"

CODES = (
    NOT_IMPLEMENTED, ARGUMENT_MISSING, REQUEST_INVALID, STALE_REVISION, DUPLICATE_EVENT,
    ILLEGAL_TRANSITION, SPOOL_UNREADABLE, SNAPSHOT_UNREADABLE, SNAPSHOT_STALE, REQUEST_ID_REUSED,
    REQUEST_NOT_BOUND, ANSWER_NOT_BOUND, CASE_COLLISION, LOCK_HELD, LEASE_HELD,
    LEASE_NOT_HELD, LEASE_INVALID, LEASE_CHILD_ALIVE, LEASE_CHILD_UNREADABLE, RECEIPT_INCOMPLETE,
    RECEIPT_TREE_MISMATCH, RECEIPT_SPOOL_SUPPLIED, RECEIPT_ORIGIN_UNKNOWN, HOLD_PREDICATE_REQUIRED, PREDICATE_EXPRESSION,
    GRANT_MISSING, GRANT_EXPIRED, GRANT_CONSUMED, GRANT_RELAY_ACTIVE, MEASUREMENT_UNREGISTERED,
    MEASUREMENT_NOT_DISCRIMINATING, MEASUREMENT_REFUSED, ADJUDICATION_OPEN, USAGE_UNKNOWN, POLICY_REFUSED,
    ADAPTER_REFUSED, ADAPTER_UNKNOWN, INTENT_KEY_REQUIRED, KEY_LOOKUP_MISSING, BASE_MOVED,
    HEAD_MOVED, BRANCH_EXISTS, BRANCH_MISSING, CHECK_REFUSED, VERSION_CONFLICT,
    LEASE_NOT_EXPIRED, TRANSCRIPT_NOT_APPROVAL, LEASE_UNSAVED,
    SCHEMA_REFUSED, INCIDENTS_UNMIGRATED, RECEIPT_EXISTS, CAP_EXCEEDED,
)


class InterfaceRefused(RuntimeError):
    """A documented refusal: the interface, the call and a code from `CODES`."""

    def __init__(self, interface, call, code, detail=None):
        if code not in CODES:
            raise ValueError(f"{code!r} is not a documented refusal code; "
                             f"add it to CODES first")
        self.interface = interface
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__(f"{interface}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


class NotImplementedRefusal(InterfaceRefused):
    """The call is fixed but its implementation belongs to another package."""

    def __init__(self, interface, call, owner, detail=None):
        self.owner = owner
        super().__init__(interface, call, NOT_IMPLEMENTED,
                         detail or f"implemented by {owner}")


# ---------------------------------------------------------------------------
# The records the interfaces exchange.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProcessIdentity:
    """A Windows process: the id plus its creation time (4.3a item 6).

    A number that has been reused is another process. `created_at is None` means
    the creation time could not be read; that never compares equal to anything,
    which is how "unreadable = held" is expressed without a guess.
    """
    pid: int
    created_at: Optional[str] = None

    @classmethod
    def current(cls):
        return cls(pid=os.getpid(), created_at=process_creation_time(os.getpid()))

    @property
    def readable(self):
        return self.created_at is not None

    def same_process(self, other):
        if other is None:
            return False
        return (self.pid == other.pid
                and self.created_at is not None
                and self.created_at == other.created_at)

    def as_dict(self):
        return {"pid": self.pid, "created_at": self.created_at}


def process_creation_time(pid):
    """The Windows creation time in 100 ns ticks, or None where unknown."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # typed, so a 64-bit handle and a DWORD pid are not truncated to int by the
    # default ctypes conversion (item 5)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                     wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME)]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        ok = kernel32.GetProcessTimes(handle, ctypes.byref(creation),
                                      ctypes.byref(exited), ctypes.byref(kernel),
                                      ctypes.byref(user))
        if not ok:
            return None
        return str((creation.dwHighDateTime << 32) | creation.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True)
class StateRequest:
    """One request file (4.3a item 1).

    `register_revision` is the revision of the request's own ticket plus the
    standing rules; a change on another ticket does not void the request.
    """
    request_id: str
    sid: str
    verb: str
    register_revision: int
    ticket_key: Optional[str] = None
    payload: Dict[str, Any] = field(default_factory=dict)
    requested_at: str = ""
    resume_hash: Optional[str] = None


@dataclass(frozen=True)
class StateAnswer:
    request_id: str
    ok: bool
    code: Optional[str] = None
    payload: Dict[str, Any] = field(default_factory=dict)
    answered_at: str = ""
    register_revision: Optional[int] = None


@dataclass(frozen=True)
class Snapshot:
    """What `status`, `next` and `doctor` read (4.3a item 1)."""
    tick: int
    tick_at: str
    payload: Dict[str, Any]
    stale: bool
    reason: Optional[str] = None


@dataclass(frozen=True)
class Lease:
    lease_id: str
    kind: str
    scope: str
    owner_id: str
    processes: Tuple[ProcessIdentity, ...] = ()
    tmp_dir: Optional[str] = None
    granted_at: str = ""
    ends_at: str = ""
    state: str = "held"
    release_owner_id: Optional[str] = None
    release_reason: Optional[str] = None
    note: Optional[str] = None


@dataclass(frozen=True)
class SlotLease:
    slot_id: str
    lane: str
    session_id: str
    agent: Optional[str] = None
    taken_at: str = ""
    ends_at: Optional[str] = None
    state: str = "held"


@dataclass(frozen=True)
class Receipt:
    """The #121 evidence fields (LED-3).

    `origin` says where the result came from; `origin="spool"` is refused, so a
    spool request can ask for a receipt and never supply one.
    """
    receipt_id: str
    ticket_key: str
    acceptance_item: str
    assignment_id: str
    provider_kind: str
    provider_id: str
    origin: str
    input_hash: str
    artifact_hash: str
    tree_hash: str
    observed_tree_hash: str
    terminal_status: str
    verified_tree: str
    issued_by: str
    issued_at: str
    run_id: Optional[str] = None
    usage_state: str = "unknown"
    usage_id: Optional[str] = None
    evidence_hash: str = ""

    EVIDENCE_FIELDS = ("acceptance_item", "assignment_id", "provider_kind",
                       "provider_id", "origin", "input_hash", "artifact_hash",
                       "tree_hash", "observed_tree_hash", "terminal_status",
                       "verified_tree", "issued_by", "issued_at")


@dataclass(frozen=True)
class Ruling:
    ruling_id: str
    kind: str
    text: str
    text_hash: str
    source_id: str
    author_kind: str
    verbatim: bool = False
    manifest_id: Optional[str] = None
    created_at: str = ""


@dataclass(frozen=True)
class Grant:
    grant_id: str
    scope: str
    state: str
    source_id: str
    source_kind: str
    expires_at: Optional[str] = None
    relay_session: Optional[str] = None
    relay_seq: Optional[int] = None
    manifest_id: Optional[str] = None
    consumed_at: Optional[str] = None
    action_id: Optional[str] = None


@dataclass(frozen=True)
class Relay:
    relay_id: str
    session_id: str
    session_name: str
    seq: int
    ruling_claimed: str
    text: str
    text_hash: str
    created_at: str = ""


@dataclass(frozen=True)
class HoldPredicate:
    """A closed-vocabulary release predicate (AUT-1 R9): typed, never free text."""
    predicate_type: str
    ticket_key: Optional[str] = None
    ticket_state: Optional[str] = None
    repo: Optional[str] = None
    pr_number: Optional[int] = None
    at_id: Optional[str] = None
    ruling_id: Optional[str] = None
    due_at: Optional[str] = None


@dataclass(frozen=True)
class Hold:
    hold_id: str
    scope: str
    reason: str
    source_id: str
    state: str
    predicates: Tuple[HoldPredicate, ...] = ()
    released_at: Optional[str] = None
    release_reason: Optional[str] = None


@dataclass(frozen=True)
class DefinitionalRuling:
    """AUT-7: candidates, a discriminating measurement and a condition state."""
    ruling_id: str
    question: str
    owner_verbatim: str
    candidates: Tuple[str, ...] = ()
    condition_text: Optional[str] = None
    condition_state: str = "OPEN"
    chosen_candidate: Optional[str] = None
    measurement_script: Optional[str] = None
    measurement_script_sha256: Optional[str] = None
    measurement_script_commit: Optional[str] = None
    condition_met_at: Optional[str] = None
    condition_evidence: Optional[str] = None


@dataclass(frozen=True)
class Measurement:
    """One run of the registered script for one candidate set."""
    measurement_id: str
    definitional_id: str
    attempt_no: int
    script_path: str
    script_sha256: str
    script_commit: str
    run_by: str
    started_at: str
    ended_at: Optional[str] = None
    results: Dict[str, Any] = field(default_factory=dict)
    discriminating: Optional[bool] = None
    refused_reason: Optional[str] = None


@dataclass(frozen=True)
class Event:
    """One ledger event. `append` refuses a stale expected revision."""
    event_id: str
    kind: str
    entity_type: str
    entity_id: str
    at: str
    actor: Optional[str] = None
    actor_role: Optional[str] = None
    ticket_key: Optional[str] = None
    run_id: Optional[str] = None
    state_from: Optional[str] = None
    state_to: Optional[str] = None
    revision_before: Optional[int] = None
    revision_after: Optional[int] = None
    evidence_hash: Optional[str] = None
    sha256: Optional[str] = None
    register_revision: Optional[int] = None
    payload: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TicketView:
    key: str
    state: str
    revision: int
    title: Optional[str] = None
    body: Optional[str] = None
    dependencies: Tuple[str, ...] = ()
    plan_locator: Optional[str] = None
    plan_digest: Optional[str] = None


@dataclass(frozen=True)
class Comment:
    comment_id: str
    author_id: str
    at: str
    body: Optional[str] = None
    key: Optional[str] = None


@dataclass(frozen=True)
class PlanView:
    locator: str
    digest: str
    version: str
    body: Optional[str] = None


@dataclass(frozen=True)
class SettingView:
    """One named setting as a platform states it (CFG-2, MRG-4).

    `state` is one of `SETTING_STATES`:

      * `present` — the platform states the setting and what it says (`value`);
      * `absent` — the platform states the setting is not set;
      * `unknown` — the read came back, but the outcome could not be shown.

    `unknown` is neither of the other two. R22: settings that are all readable
    while the outcome could not be shown refuse dispatch, so a consumer must be
    able to tell "not shown" apart from "present" and from "absent". `value` is
    the platform's own words for what the setting says (`"owner only"`,
    `"required: 1"`), never the governor's reading of it.
    """
    name: str
    state: str
    value: Optional[str] = None


@dataclass(frozen=True)
class FieldView:
    """One ticket field as the tracker holds it (PLN-4).

    `value` is the field's text exactly. `version` is the adapter's own token of
    what it read — a platform that has none uses the hash of the value — and it
    is only ever compared with a version the **same** adapter answered, so a
    consumer never invents one and the suite never demands `"v1"`.
    """
    value: str
    version: str


@dataclass(frozen=True)
class Found:
    """The remote object an intent key names (LED-4 read-back)."""
    key: str
    remote_id: str
    kind: str
    body_hash: Optional[str] = None


@dataclass(frozen=True)
class PrView:
    """A pull request, with every field a merge decision reads."""
    repo: str
    number: int
    head_ref: str
    head_sha: str
    base_ref: str
    base_sha: str
    author_id: str
    state: str
    mergeable: Optional[bool] = None
    merge_sha: Optional[str] = None
    approvals: Tuple[str, ...] = ()
    checks: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Compare:
    base_ref: str
    head_ref: str
    up_to_date: bool
    ahead: int = 0
    behind: int = 0


@dataclass(frozen=True)
class RefWrite:
    ref: str
    sha: str
    created: bool
    key: Optional[str] = None


@dataclass(frozen=True)
class RunView:
    run_id: str
    sha: str
    status: str
    log: str = ""
    jobs: Tuple[str, ...] = ()
    # The host's own start time of the run, UTC with `Z`. `None` means the host
    # does not say, and a consumer that needs an order refuses rather than
    # guessing (MRG-1); a time without `Z` is not a time this interface carries.
    started_at: Optional[str] = None


@dataclass(frozen=True)
class Delivery:
    """The result of one write, read back (CLO-1, MRG-1, LED-3)."""
    state: str
    key: Optional[str] = None
    remote_id: Optional[str] = None
    read_back: Optional[str] = None
    mismatch: Optional[str] = None


@dataclass(frozen=True)
class InitReport:
    project_id: str
    state_root: str
    control_version: int
    created: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ReconcileReport:
    changed: Tuple[str, ...] = ()
    diverged: Tuple[str, ...] = ()
    register_revision: Optional[int] = None


@dataclass(frozen=True)
class NextAction:
    """`next` names exactly one legal action (OPS-1)."""
    action: str
    ticket_key: Optional[str] = None
    reason: Optional[str] = None


# ---------------------------------------------------------------------------
# The interfaces.
# ---------------------------------------------------------------------------

@runtime_checkable
class StateService(Protocol):
    """Request/answer over the spool directory; the snapshot for readers."""

    def submit(self, request: StateRequest) -> StateAnswer:
        """Write the request, wait for its answer file, return it.

        STALE_REVISION is raised only when the revision of the ticket the
        request names — or the standing-rules revision it carries — is older
        than the register's (LED-2 R24). A change on another ticket does not
        void a request. REQUEST_INVALID for a malformed request,
        REQUEST_ID_REUSED for an id already used, SPOOL_UNREADABLE.
        """

    def snapshot(self) -> Snapshot:
        """The governor's last tick snapshot; STALE after two ticks."""


@runtime_checkable
class LeaseStore(Protocol):
    """Every write here (and every `Ledger.append`) can refuse LOCK_HELD: the
    store is busy, the call changed nothing, and the same call may be retried.
    It is the one retryable refusal — every other code means the call will fail
    the same way again.
    """

    def acquire(self, kind: str, scope: str, owner_id: str,
                processes: Sequence[ProcessIdentity], ttl_seconds: int,
                tmp_dir: Optional[str] = None) -> Lease:
        """Take a lease; LEASE_HELD when a live or expired holder exists,
        LEASE_INVALID for a kind outside the closed list or an empty scope,
        LOCK_HELD when the store is busy (retryable)."""

    def add_process(self, lease_id: str, process: ProcessIdentity,
                    role: Optional[str] = None) -> Lease:
        """Record one more process under a held lease (a delegate, a child).

        LEASE_NOT_HELD when the lease is not held, LEASE_INVALID when the
        process identity or the lease cannot describe a process (a folder, a
        kind outside the closed list), LOCK_HELD when the store is busy.
        """

    def release(self, lease_id: str, owner_id: str,
                reason: Optional[str] = None) -> Lease:
        """Release by owner id; LEASE_NOT_HELD when the caller is not it,
        LOCK_HELD when the store is busy (retryable)."""

    def release_overdue(self, lease_id: str, lead_id: str, reason: str,
                        process_list: Sequence[ProcessIdentity]) -> Lease:
        """The lead's release of a lease past its end time, with the process
        list on record (STO-2). LEASE_NOT_EXPIRED while it is inside its time,
        LOCK_HELD when the store is busy (retryable)."""

    def overdue(self, now: Optional[str] = None,
                grace_seconds: int = 60) -> List[dict]:
        """Held leases past their end beyond the grace, as page rows (STO-2).

        One row per held lease: `page="lease_overdue"` with `overdue_seconds`,
        or `page="lease_unreadable"` when that row's end time cannot be read —
        one bad row is reported as such and never hides the others. `[]` is a
        legitimate answer and is never `None`; LEASE_INVALID for a `now` that is
        not the one UTC shape, LOCK_HELD when the store is busy (retryable).
        """

    def held(self, scope: Optional[str] = None) -> List[Lease]:
        """Held leases, never None; [] is a legitimate answer."""

    def reclaim(self, lease_id: str, live: Sequence[ProcessIdentity]) -> Lease:
        """Reclaim an expired lease; LEASE_NOT_EXPIRED before its end time,
        LEASE_CHILD_ALIVE for a live process, LEASE_CHILD_UNREADABLE for
        `ProcessIdentity(pid, created_at=None)`, LOCK_HELD when the store is
        busy (retryable)."""

    def acquire_remote_write(self, repo: str, owner_id: str,
                             processes: Sequence[ProcessIdentity],
                             ttl_seconds: int) -> Lease:
        """The one remote-write holder for a repo; the key is case-insensitive."""

    def acquire_slot(self, lane: str, session_id: str, agent: Optional[str],
                     ttl_seconds: int) -> SlotLease:
        """One slot of the dynamic cap (GOV-6); `CAP_EXCEEDED` when the lane is
        at its cap, which P06's meter sets and this signature does not carry."""

    def release_slot(self, slot_id: str, session_id: str) -> SlotLease:
        """Release a slot; LEASE_NOT_HELD when the caller is not the holder."""

    def held_slots(self, lane: Optional[str] = None) -> List[SlotLease]:
        """Held slots, never None; [] is a legitimate answer."""


@runtime_checkable
class ReceiptStore(Protocol):
    def issue(self, receipt: Receipt) -> Receipt:
        """Write a receipt the governor observed (LED-3).

        RECEIPT_INCOMPLETE for a missing evidence field, RECEIPT_TREE_MISMATCH
        when the verified tree is not the tree the governor saw,
        RECEIPT_SPOOL_SUPPLIED for `origin="spool"`, RECEIPT_ORIGIN_UNKNOWN for
        an origin outside the closed list.
        """

    def read(self, receipt_id: str) -> Receipt:
        """One receipt; RECEIPT_INCOMPLETE when it does not exist."""

    def validate(self, receipt_id: str, tree_hash: str) -> Receipt:
        """The receipt only when it is for this tree; RECEIPT_TREE_MISMATCH."""


@runtime_checkable
class AuthorityRegister(Protocol):
    def revision(self, ticket_key: Optional[str] = None) -> int:
        """The revision a request for `ticket_key` must carry (LED-2 R24).

        One rule: the revision is that ticket's own plus the standing rules; a
        change on another ticket does not move it. `ticket_key=None` is the
        standing-rules revision alone.
        """

    def record_ruling(self, ruling: Ruling) -> Ruling:
        """Store one ruling; a non-owner author makes it data, not authority."""

    def record_grant(self, grant: Grant) -> Grant:
        """GRANT_RELAY_ACTIVE for a relay grant (a relay approves nothing) and
        TRANSCRIPT_NOT_APPROVAL for a grant sourced from a transcript
        (`source_kind='user_message'`): the owner channel is a tracker or PR
        comment by the owner account (AUT-2)."""

    def record_relay(self, relay: Relay) -> Relay:
        """Store one relay with its session and sequence."""

    def grants(self, scope: str, at: Optional[str] = None) -> List[Grant]:
        """Live grants for a scope; [] is legitimate."""

    def require_grant(self, scope: str, at: Optional[str] = None) -> Grant:
        """The one grant that authorises this action: GRANT_MISSING,
        GRANT_EXPIRED, GRANT_CONSUMED (a grant passes one action)."""

    def holds(self, scope: Optional[str] = None) -> List[Hold]:
        """Holds, held and released; [] is legitimate."""

    def release_hold(self, hold_id: str, reason: str, source_id: str) -> Hold:
        """Release a hold with its reason and the owner source; the reason is
        required, because a released hold records why."""

    def consume_grant(self, grant_id: str, action_id: str,
                      event_id: str) -> Grant:
        """Consume a grant for one named action; GRANT_CONSUMED on a second."""

    def place_hold(self, scope: str, reason: str, source_id: str,
                   predicates: Sequence[HoldPredicate]) -> Hold:
        """HOLD_PREDICATE_REQUIRED for no predicate, PREDICATE_EXPRESSION for
        anything outside the closed vocabulary."""

    def evaluate_hold(self, hold_id: str, facts: Dict[str, Any]) -> Hold:
        """Evaluate the typed predicates against `facts`, a mapping keyed by
        predicate type:

            {"ticket_status": {ticket_key: state},
             "pr_merged": {repo: {number: bool}},
             "at_green": {at_id: bool},
             "ruling_present": {ruling_id: bool},
             "now": "2026-12-21T00:00:00"}

        A fact the mapping does not carry is unmet, never met: a hold releases
        only when every predicate is met.
        """

    def record_definitional(self, ruling: DefinitionalRuling) -> DefinitionalRuling:
        """MEASUREMENT_UNREGISTERED (no registered script, its commit or its
        hash), MEASUREMENT_NOT_DISCRIMINATING for a measurement that gives one
        result for every candidate."""

    def record_measurement(self, measurement: Measurement) -> Measurement:
        """Record one run; a refused or crashed run may be run again
        (MEASUREMENT_REFUSED names the attempt, not a permanent state).
        MEASUREMENT_NOT_DISCRIMINATING when the results give one value for
        every candidate, whatever the caller claims."""

    def record_condition_met(self, ruling_id: str, at: str,
                             evidence: str) -> DefinitionalRuling:
        """Record that a conditional ruling's condition was met, with its time
        and the evidence; ARGUMENT_MISSING without either."""

    def decide_definitional(self, ruling_id: str, candidate: str,
                            source_id: str) -> DefinitionalRuling:
        """ADJUDICATION_OPEN while the condition is unmet."""


@runtime_checkable
class Ledger(Protocol):
    def connection(self):
        """A migrated connection on the real schema, owned by this ledger.

        The contract suite appends on this connection, so an implementation whose
        foreign keys are on meets the rows the cases need
        (`contract_suite.seed`). The suite never opens a database of its own and
        keeps no module-global connection, so it runs twice in one process (F1).
        """

    def append(self, conn, event: Event, expected_revision: int) -> Event:
        """Append one event on the caller's connection (LED-1).

        `conn` is the connection `connection()` handed out, and the call runs
        inside the caller's transaction: it never commits and never opens its
        own, so P03, P04, P07 and P12 compose it with their own writes.

        One revision rule (F2), for every entity: the entity's current revision
        is the highest `revision_after` recorded for (entity_type, entity_id),
        0 when there is none. `expected_revision` is compared with it —
        STALE_REVISION when they differ — and the stored event carries
        `revision_before` = current and `revision_after` = current + 1, whether
        or not it changes a state. No caller supplies either number: the
        ledger computes them, and a `revision_before`/`revision_after` on the
        incoming event is overwritten. A creation event (state_from is None) is
        the first revision of its entity. DUPLICATE_EVENT for an id already
        used, ILLEGAL_TRANSITION for a closed-vocabulary pair.
        """

    def events(self, entity_type: str, entity_id: str) -> List[Event]:
        """The entity's events, in sequence; [] is legitimate."""


@runtime_checkable
class TrackerAdapter(Protocol):
    """TRK-2: one interface; S-PLN owns its conformance suite and fake."""

    def read_ticket(self, key: str) -> TicketView:
        """One ticket: its own status text, and the keys it waits for (TRK-1, TRK-2).

        `TicketView.state` is the tracker's own status text, unchanged: which
        texts mean workable, done or held is the project's config
        (`tracker.statuses {workable, done, held}`), not the adapter's.

        [T4] `TicketView.dependencies` is **always** the keys that must be complete
        before this ticket. The adapter normalises: it is given the config's
        tracker link (`tracker.blocks_link`, the link's name and direction) when
        it is constructed, reads only that link, and reports the blockers — never
        the tickets this one blocks. A link it cannot read makes the ticket
        **unreadable** (`ADAPTER_UNKNOWN`), never a ticket with no dependencies.

        ARGUMENT_MISSING on an empty key; ADAPTER_UNKNOWN is a refusal.
        """

    def list_ready(self, query: Dict[str, Any]) -> List[TicketView]:
        """The board: every ticket of the selection that is **not finished**.

        The adapter offers and judges nothing. A ticket that is not finished
        comes back with its state and its dependencies, and a member of a
        dependency cycle is offered like any other: whether a ticket is ready,
        blocked or in a cycle is `core/readiness.py`'s call (TRK-1), made on the
        whole board. A finished ticket is left out, and the filter runs **before**
        the paging, so a page before the last one is never empty.

        [T1] The adapter offers and judges nothing: ready, blocked and cyclic are
        `core/readiness.py`'s call on the whole board.
        [T2] The filter runs **before** the paging, so a page before the last one
        is never empty.
        [T3] The query carries the selection (`keys`), and pages with `page` (from
        1) and `page_size`. One call answers **one** page, and an empty list ends
        the
        read: a short page is not the end, because a server may cap the size below
        what was asked.
        """

    def comment(self, key: str, body: str, intent_key: str) -> Delivery:
        """INTENT_KEY_REQUIRED on an empty key (LED-4)."""

    def transition(self, key: str, state: str, source_id: str,
                   intent_key: str) -> Delivery:
        """ILLEGAL_TRANSITION for a state outside the ticket vocabulary."""

    def lookup_by_key(self, intent_key: str) -> Found:
        """The remote object carrying `bvh:<intent id>`; KEY_LOOKUP_MISSING when
        none is found (not "not written" — the settle rule is the governor's).

        `Found.kind` is `"field"` for a `set_field` write (LED-4's `field_write`
        row in `core/remote_writes.py`), `"comment"` for a comment and `"plan"`
        for a published plan, so the writer can tell the object it meant from
        another with the same key.
        """

    def read_comments(self, key: str) -> List[Comment]:
        """Comments with their id, author id and time."""
    def publish_plan(self, key: str, plan: PlanView, expected_version: str,
                     intent_key: str) -> Delivery:
        """Publish the plan over `expected_version` and read it back.

        The tracker gives the published plan **its own locator** — a comment id
        or whatever its home names an object by — so an outbound `PlanView` may
        carry `locator=""` and the read-back still names one: a published plan
        whose locator reads back empty is the same as no plan, and a planner lane
        would draft over it. VERSION_CONFLICT when the tracker's version is not
        the expected one, so a plan edit race loses nothing (PLN-3).
        """

    def read_plan(self, key: str) -> PlanView:
        """The plan as the tracker holds it (PLN-1, PLN-3 read-back).

        A plan the tracker does not hold is an **answer, not a refusal**:
        `PlanView(locator="", digest="", version=<the value a first
        publish_plan takes as expected_version>, body=None)`. The empty locator
        and digest mean "the home was read and holds no plan", so a planner lane
        may draft, and a first publish passes that `version` as its
        expected_version.

        Every other outcome is "not known": `ADAPTER_UNKNOWN` (an unknown ticket,
        or a home that cannot be read) and `ADAPTER_REFUSED` (a read the
        principal may not make) mean no draft and no dispatch — drafting over a
        plan that exists but could not be read is the fault PLN-2 forbids. A
        half-empty view (a locator without a digest, or the reverse) is a
        refusal, not a plan.
        """

    def set_field(self, key: str, field: str, value: str,
                  expected_version: str, intent_key: str) -> Delivery:
        """Write one named field over the version that was read (PLN-4, LED-4).

        `VERSION_CONFLICT` when the field's version is not `expected_version`,
        and **nothing is written**: two editors over the same read cannot both
        land. The field then holds `value` exactly, and the write's key lives in
        [T5] a **note comment** on the ticket, written **after** the field, so a
        lookup can still find the write once somebody else has overwritten the
        field itself.

        [T6] A tracker that answers `lookup_by_key` for a field write returns
        `Found(kind="field")` with `body_hash` = the SHA-256 of the field's
        **current value, read now** (`hashlib.sha256(value.encode("utf-8"))`),
        never of the value with the key line appended.

        ARGUMENT_MISSING for an empty key, field or value; INTENT_KEY_REQUIRED on
        an empty key; ADAPTER_REFUSED for a field the adapter will not write,
        with the field named in the detail; DUPLICATE_EVENT when the intent key
        is already spent on a different write (another ticket, another value).
        """

    def read_field(self, key: str, field: str) -> FieldView:
        """One named field of a ticket, with the version it was read at (PLN-4).

        ARGUMENT_MISSING for an empty key or field. An unknown ticket, a field
        the tracker does not hold, and a field the adapter will not read are
        refusals (ADAPTER_UNKNOWN, ADAPTER_REFUSED): "not known" is never an
        empty value.
        """

    def read_settings(self) -> List[SettingView]:
        """The tracker conditions the project relies on, as the tracker states
        them (CFG-2, MRG-4).

        One entry per setting name, `state` from `SETTING_STATES`, `value` the
        platform's own words. A setting the tracker states as not set is
        `absent` and one whose outcome could not be shown is `unknown`, so an
        empty or short list is never "all present": a consumer names the
        setting it did not get rather than reading a quiet board. ADAPTER_UNKNOWN
        when the tracker cannot be read at all.

        [T7] The done category is named **status by status**, because one name for
        all of them hides a transition nobody restricted: `done_statuses` is
        `present` with `value` the names of every status of the done category,
        one per line, and each named status carries its own `owner_only:<status>`
        `present` with the platform's words for the restriction. A named status
        without its `owner_only:<status>` is a transition left open. A rule that
        has no effect (zero approvals, an empty list) is stated `absent`, not
        `present`, with its value beside it.
        """

    def validate_delivery(self, key: str, expected: Delivery) -> Delivery:
        """CLO-1/MRG-1: written, read back, and the same object."""


@runtime_checkable
class CodeHost(Protocol):
    """TRK-2: the branch, PR, run and check surface the train and the bar read."""

    def read_head(self, ref: str) -> str:
        """The commit a branch points at; ADAPTER_UNKNOWN when unreadable."""

    def tree_of(self, rev: str) -> str:
        """The tree of a commit or ref."""

    def read_blob(self, rev: str, path: str) -> bytes:
        """A file's bytes at a revision (the G0 manifest is read this way)."""

    def compare(self, base_ref: str, head_ref: str) -> Compare:
        """Up to date, and how far ahead or behind."""

    def create_branch(self, name: str, rev: str, intent_key: str) -> RefWrite:
        """Create a branch; BRANCH_EXISTS when it is already there."""

    def update_branch(self, name: str, rev: str, expected_sha: str,
                      intent_key: str) -> RefWrite:
        """Move a branch from `expected_sha`; HEAD_MOVED when it is not that."""

    def open_pr(self, head_ref: str, base_ref: str, title: str, body: str,
                intent_key: str) -> int:
        """Open a pull request; returns its number."""

    def pr_state(self, number: int) -> PrView:
        """Head ref, head SHA, base ref, base SHA, author id and mergeability."""

    def merge(self, number: int, expected_head: str, expected_base: str,
              message: str, intent_key: str) -> str:
        """Merge pinned to the head and the base the train composed on.

        BASE_MOVED when the base is not `expected_base`, HEAD_MOVED when the PR
        head is not `expected_head`.
        """

    def post_check(self, sha: str, name: str, state: str, summary: str,
                   intent_key: str) -> Delivery:
        """Post a commit check; CHECK_REFUSED when the host will not take it."""

    def approve(self, number: int, expected_head: str, intent_key: str) -> Delivery:
        """Approve a PR at a head; HEAD_MOVED when the head is not that one, so
        an approval never lands on an unevaluated head (MRG-1)."""

    def revoke_approval(self, number: int, intent_key: str) -> Delivery:
        """Revoke the governor's approval."""

    def lookup_by_key(self, intent_key: str) -> Found:
        """The PR, merge, check or approval carrying `bvh:<intent id>` (LED-4);
        KEY_LOOKUP_MISSING when the host has none."""

    def list_prs(self, base_ref: str) -> List[PrView]:
        """Open PRs whose base is `base_ref`; [] is legitimate."""

    def read_pr_comments(self, number: int) -> List[Comment]:
        """PR comments with their id, author id and time."""

    def required_checks(self, ref: str) -> List[str]:
        """The required-check names the branch's rule asks for (MRG-1)."""

    def read_settings(self, ref: str) -> List[SettingView]:
        """The branch restrictions `ref` carries, as the host states them
        (CFG-2, MRG-4).

        One entry per setting name, `state` from `SETTING_STATES`, `value` the
        platform's own words (`"owner only"`, `"required: 1"`).

        [T8] `ref` is a full ref name, or a **pattern with one trailing `*`**
        (`release/*`). The answer for a pattern is, per setting, the **weakest**
        over every ref that matches it **and** over a ref that would be created
        under it — `absent` weaker than `unknown`, `unknown` weaker than
        `present` — because a rule that holds on one branch under the pattern is
        no rule for the branches to come; where the host cannot tell, the state is
        `unknown`. A rule that has no effect (zero approvals, an empty list) is
        stated `absent`, not `present`, with its value beside it.

        ARGUMENT_MISSING on an empty ref; ADAPTER_UNKNOWN when the host does not
        know the ref: a ref nobody can read is not a branch with no restrictions,
        because that would read as "everything allowed" (CFG-2 refuses on a
        configured ref it cannot read, naming it).
        """

    def runs_for_commit(self, repo: str, sha: str) -> List[RunView]:
        """Every run for exactly this commit; [] is legitimate and is not a pass.

        The order is the **host's own and unspecified**: a consumer that needs an
        order sorts by `RunView.started_at`, and one that needs a run the host did
        not start refuses rather than guessing.
        """

    def read_run(self, run_id: str) -> RunView:
        """One run by id, with its status and job list.

        [T9] `RunView.started_at` is the host's own start time: UTC with `Z`,
        seconds
        and optional fractions (`2026-12-24T10:00:00.123Z`), and a value that is
        not a real date and time is not a time this interface carries. `None`
        means the host does not say, and a consumer that needs an order refuses
        rather than guessing (MRG-1).
        """

    def validate_delivery(self, repo: str, number: int,
                          expected: Delivery) -> Delivery:
        """CLO-2: the remote branch and PR at the commit the lane verified."""


DOCUMENTED_REFUSALS = {
    # The store-level codes (`LOCK_HELD`, `SCHEMA_REFUSED`) are named on every
    # call of every store interface: the register maps a busy store and a store
    # of the wrong shape on any read or write (core/grant_register.py's
    # `_store_refusal`), and a consumer retries or stops on either. They are
    # also in IMPLICIT_REFUSALS, so no per-call case is owed for them.
    "StateService": {
        "submit": (STALE_REVISION, REQUEST_INVALID, REQUEST_ID_REUSED,
                   CASE_COLLISION, SPOOL_UNREADABLE, LOCK_HELD, SCHEMA_REFUSED,
                   NOT_IMPLEMENTED),
        "snapshot": (LOCK_HELD, SCHEMA_REFUSED, NOT_IMPLEMENTED),
    },
    "LeaseStore": {
        "acquire": (LEASE_HELD, LEASE_INVALID, ARGUMENT_MISSING, LOCK_HELD,
                    SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "add_process": (LEASE_NOT_HELD, LEASE_INVALID, ARGUMENT_MISSING,
                        LOCK_HELD, SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "release": (LEASE_INVALID, LEASE_NOT_HELD, ARGUMENT_MISSING, LOCK_HELD,
                    SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "release_overdue": (LEASE_INVALID, LEASE_NOT_HELD, LEASE_NOT_EXPIRED, ARGUMENT_MISSING,
                            LOCK_HELD, SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "overdue": (ARGUMENT_MISSING, LEASE_INVALID, LOCK_HELD, SCHEMA_REFUSED,
                    NOT_IMPLEMENTED),
        "held": (LEASE_INVALID, LOCK_HELD, SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "reclaim": (LEASE_INVALID, LEASE_NOT_HELD, LEASE_NOT_EXPIRED, LEASE_CHILD_ALIVE,
                    LEASE_CHILD_UNREADABLE, ARGUMENT_MISSING, LOCK_HELD,
                    SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "acquire_remote_write": (LEASE_HELD, LEASE_INVALID, ARGUMENT_MISSING,
                                 LOCK_HELD, SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "acquire_slot": (LEASE_HELD, LEASE_INVALID, ARGUMENT_MISSING, LOCK_HELD,
                         SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "release_slot": (LEASE_INVALID, LEASE_NOT_HELD, ARGUMENT_MISSING, LOCK_HELD,
                         SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "held_slots": (LEASE_INVALID, LOCK_HELD, SCHEMA_REFUSED,
                       NOT_IMPLEMENTED),
    },
    "ReceiptStore": {
        "issue": (RECEIPT_INCOMPLETE, RECEIPT_TREE_MISMATCH,
                  RECEIPT_SPOOL_SUPPLIED, RECEIPT_ORIGIN_UNKNOWN,
                  RECEIPT_EXISTS, DUPLICATE_EVENT, LOCK_HELD, SCHEMA_REFUSED,
                  NOT_IMPLEMENTED),
        "read": (RECEIPT_INCOMPLETE, ARGUMENT_MISSING, LOCK_HELD,
                 SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "validate": (RECEIPT_TREE_MISMATCH, RECEIPT_INCOMPLETE, ARGUMENT_MISSING,
                     LOCK_HELD, SCHEMA_REFUSED, NOT_IMPLEMENTED),
    },
    "AuthorityRegister": {
        "revision": (ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED,
                     NOT_IMPLEMENTED),
        "record_ruling": (ARGUMENT_MISSING, DUPLICATE_EVENT,
                          TRANSCRIPT_NOT_APPROVAL, LOCK_HELD, SCHEMA_REFUSED,
                          NOT_IMPLEMENTED),
        "record_grant": (GRANT_RELAY_ACTIVE, TRANSCRIPT_NOT_APPROVAL,
                         GRANT_CONSUMED, DUPLICATE_EVENT, ARGUMENT_MISSING,
                         LOCK_HELD, SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "record_relay": (ARGUMENT_MISSING, DUPLICATE_EVENT, LOCK_HELD,
                         SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "grants": (ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED,
                   NOT_IMPLEMENTED),
        "require_grant": (GRANT_MISSING, GRANT_EXPIRED, GRANT_CONSUMED,
                          ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED,
                          NOT_IMPLEMENTED),
        "consume_grant": (GRANT_CONSUMED, GRANT_MISSING, GRANT_EXPIRED,
                          DUPLICATE_EVENT, ARGUMENT_MISSING, LOCK_HELD,
                          SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "place_hold": (HOLD_PREDICATE_REQUIRED, PREDICATE_EXPRESSION,
                       DUPLICATE_EVENT, TRANSCRIPT_NOT_APPROVAL,
                       GRANT_RELAY_ACTIVE, ARGUMENT_MISSING, LOCK_HELD,
                       SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "evaluate_hold": (ARGUMENT_MISSING, DUPLICATE_EVENT, LOCK_HELD,
                          SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "holds": (ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED,
                  NOT_IMPLEMENTED),
        "release_hold": (GRANT_RELAY_ACTIVE, TRANSCRIPT_NOT_APPROVAL,
                         DUPLICATE_EVENT, ARGUMENT_MISSING, LOCK_HELD,
                         SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "record_definitional": (MEASUREMENT_UNREGISTERED, DUPLICATE_EVENT,
                                ADJUDICATION_OPEN, ARGUMENT_MISSING, LOCK_HELD,
                                SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "record_measurement": (MEASUREMENT_REFUSED,
                               MEASUREMENT_NOT_DISCRIMINATING, DUPLICATE_EVENT,
                               ADJUDICATION_OPEN, ARGUMENT_MISSING, LOCK_HELD,
                               SCHEMA_REFUSED, NOT_IMPLEMENTED),
        "record_condition_met": (ADJUDICATION_OPEN, DUPLICATE_EVENT,
                                 ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED,
                                 NOT_IMPLEMENTED),
        "decide_definitional": (ADJUDICATION_OPEN, ARGUMENT_MISSING,
                                MEASUREMENT_NOT_DISCRIMINATING, LOCK_HELD,
                                SCHEMA_REFUSED, NOT_IMPLEMENTED),
    },
    "Ledger": {
        "connection": (NOT_IMPLEMENTED,),
        "append": (STALE_REVISION, DUPLICATE_EVENT, ILLEGAL_TRANSITION,
                   ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED,
                   NOT_IMPLEMENTED),
        "events": (ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED,
                   NOT_IMPLEMENTED),
    },
    "TrackerAdapter": {
        "read_ticket": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "list_ready": (ADAPTER_UNKNOWN, NOT_IMPLEMENTED),
        "comment": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, NOT_IMPLEMENTED),
        "transition": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, ILLEGAL_TRANSITION,
                       NOT_IMPLEMENTED),
        "lookup_by_key": (ARGUMENT_MISSING, KEY_LOOKUP_MISSING, NOT_IMPLEMENTED),
        "read_comments": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "publish_plan": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, VERSION_CONFLICT,
                         NOT_IMPLEMENTED),
        "read_plan": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "set_field": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, VERSION_CONFLICT,
                      DUPLICATE_EVENT, NOT_IMPLEMENTED),
        "read_field": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "read_settings": (NOT_IMPLEMENTED,),
        "validate_delivery": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
    },
    "CodeHost": {
        "read_head": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "tree_of": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "read_blob": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "compare": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "create_branch": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, BRANCH_EXISTS,
                          NOT_IMPLEMENTED),
        "update_branch": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, HEAD_MOVED,
                          BRANCH_MISSING, NOT_IMPLEMENTED),
        "open_pr": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, NOT_IMPLEMENTED),
        "pr_state": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "merge": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, BASE_MOVED, HEAD_MOVED,
                  NOT_IMPLEMENTED),
        "post_check": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, CHECK_REFUSED,
                       NOT_IMPLEMENTED),
        "approve": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED, HEAD_MOVED,
                    NOT_IMPLEMENTED),
        "revoke_approval": (ARGUMENT_MISSING, INTENT_KEY_REQUIRED,
                            NOT_IMPLEMENTED),
        "lookup_by_key": (ARGUMENT_MISSING, KEY_LOOKUP_MISSING, NOT_IMPLEMENTED),
        "list_prs": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "read_pr_comments": (ARGUMENT_MISSING, ADAPTER_UNKNOWN, NOT_IMPLEMENTED),
        "required_checks": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "read_settings": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "runs_for_commit": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "read_run": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "validate_delivery": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
    },
}

# Which package owes each interface. The stub names its owner.
STUB_OWNERS = {
    "StateService": "P01",
    "LeaseStore": "P05",
    "ReceiptStore": "P04",
    "AuthorityRegister": "P07",
    "Ledger": "P02",
    "TrackerAdapter": "S-PLN",
    "CodeHost": "S5",
}

INTERFACE_METHODS = {name: tuple(methods) for name, methods in
                     DOCUMENTED_REFUSALS.items()}

# Codes a consumer must accept from any call of the interface, not only the ones
# a per-call list names: `not_implemented` (above), and for the two adapters the
# transport codes — an adapter that cannot reach its host is not behaving badly.
IMPLICIT_REFUSALS = {
    "TrackerAdapter": (ADAPTER_UNKNOWN, ADAPTER_REFUSED),
    "CodeHost": (ADAPTER_UNKNOWN, ADAPTER_REFUSED),
    # A busy store is a retryable refusal from any call, and a store of the
    # wrong shape is a stop, whichever call meets it; a consumer retries or
    # stops rather than switching on them, so no per-call case is owed. Every
    # call's own list still names them.
    "LeaseStore": (LEASE_INVALID, LOCK_HELD, SCHEMA_REFUSED),
    "Ledger": (LOCK_HELD, SCHEMA_REFUSED),
    "ReceiptStore": (LOCK_HELD, SCHEMA_REFUSED),
    # a closed register's connection refuses with argument_missing (the
    # register maps sqlite3.ProgrammingError there), whichever call meets it
    "AuthorityRegister": (ARGUMENT_MISSING, LOCK_HELD, SCHEMA_REFUSED),
    "StateService": (LOCK_HELD, SCHEMA_REFUSED),
}

# The vocabulary an adapter's transition() speaks: the same closed ticket list,
# so a tracker write cannot invent a state the ledger does not have.
TICKET_STATES = state_schema.TICKET_STATES

# What a platform's answer about one setting may be (CFG-2, R22): `unknown` is
# the answer for a setting that could be read while its outcome could not be
# shown, so it never compares equal to `present` or to `absent`.
SETTING_STATES = ("present", "absent", "unknown")


def interface_methods(interface):
    return INTERFACE_METHODS[interface]


# ---------------------------------------------------------------------------
# The stubs. Every call refuses; nothing returns a value.
# ---------------------------------------------------------------------------

class _Unimplemented:
    interface = ""

    def _refuse(self, call, *args, **kwargs):
        raise NotImplementedRefusal(self.interface, call, STUB_OWNERS[self.interface])


class UnimplementedStateService(_Unimplemented):
    interface = "StateService"

    def submit(self, request, *args, **kwargs):
        self._refuse("submit", request)

    def snapshot(self, *args, **kwargs):
        self._refuse("snapshot")


class UnimplementedLeaseStore(_Unimplemented):
    interface = "LeaseStore"

    def acquire(self, *args, **kwargs):
        self._refuse("acquire")

    def add_process(self, *args, **kwargs):
        self._refuse("add_process")

    def release(self, *args, **kwargs):
        self._refuse("release")

    def release_overdue(self, *args, **kwargs):
        self._refuse("release_overdue")

    def overdue(self, *args, **kwargs):
        self._refuse("overdue")

    def held(self, *args, **kwargs):
        self._refuse("held")

    def reclaim(self, *args, **kwargs):
        self._refuse("reclaim")

    def acquire_remote_write(self, *args, **kwargs):
        self._refuse("acquire_remote_write")

    def acquire_slot(self, *args, **kwargs):
        self._refuse("acquire_slot")

    def release_slot(self, *args, **kwargs):
        self._refuse("release_slot")

    def held_slots(self, *args, **kwargs):
        self._refuse("held_slots")


class UnimplementedReceiptStore(_Unimplemented):
    interface = "ReceiptStore"

    def issue(self, *args, **kwargs):
        self._refuse("issue")

    def read(self, *args, **kwargs):
        self._refuse("read")

    def validate(self, *args, **kwargs):
        self._refuse("validate")


class UnimplementedAuthorityRegister(_Unimplemented):
    interface = "AuthorityRegister"

    def revision(self, *args, **kwargs):
        self._refuse("revision")

    def record_ruling(self, *args, **kwargs):
        self._refuse("record_ruling")

    def record_grant(self, *args, **kwargs):
        self._refuse("record_grant")

    def record_relay(self, *args, **kwargs):
        self._refuse("record_relay")

    def grants(self, *args, **kwargs):
        self._refuse("grants")

    def require_grant(self, *args, **kwargs):
        self._refuse("require_grant")

    def consume_grant(self, *args, **kwargs):
        self._refuse("consume_grant")

    def place_hold(self, *args, **kwargs):
        self._refuse("place_hold")

    def evaluate_hold(self, *args, **kwargs):
        self._refuse("evaluate_hold")

    def holds(self, *args, **kwargs):
        self._refuse("holds")

    def release_hold(self, *args, **kwargs):
        self._refuse("release_hold")

    def record_definitional(self, *args, **kwargs):
        self._refuse("record_definitional")

    def record_measurement(self, *args, **kwargs):
        self._refuse("record_measurement")

    def record_condition_met(self, *args, **kwargs):
        self._refuse("record_condition_met")

    def decide_definitional(self, *args, **kwargs):
        self._refuse("decide_definitional")


class UnimplementedLedger(_Unimplemented):
    interface = "Ledger"

    def connection(self, *args, **kwargs):
        self._refuse("connection")

    def append(self, *args, **kwargs):
        self._refuse("append")

    def events(self, *args, **kwargs):
        self._refuse("events")


class UnimplementedTrackerAdapter(_Unimplemented):
    interface = "TrackerAdapter"

    def read_ticket(self, *args, **kwargs):
        self._refuse("read_ticket")

    def list_ready(self, *args, **kwargs):
        self._refuse("list_ready")

    def comment(self, *args, **kwargs):
        self._refuse("comment")

    def transition(self, *args, **kwargs):
        self._refuse("transition")

    def lookup_by_key(self, *args, **kwargs):
        self._refuse("lookup_by_key")

    def read_comments(self, *args, **kwargs):
        self._refuse("read_comments")

    def publish_plan(self, *args, **kwargs):
        self._refuse("publish_plan")

    def read_plan(self, *args, **kwargs):
        self._refuse("read_plan")

    def set_field(self, *args, **kwargs):
        self._refuse("set_field")

    def read_field(self, *args, **kwargs):
        self._refuse("read_field")

    def read_settings(self, *args, **kwargs):
        self._refuse("read_settings")

    def validate_delivery(self, *args, **kwargs):
        self._refuse("validate_delivery")


class UnimplementedCodeHost(_Unimplemented):
    interface = "CodeHost"

    def read_head(self, *args, **kwargs):
        self._refuse("read_head")

    def tree_of(self, *args, **kwargs):
        self._refuse("tree_of")

    def read_blob(self, *args, **kwargs):
        self._refuse("read_blob")

    def compare(self, *args, **kwargs):
        self._refuse("compare")

    def create_branch(self, *args, **kwargs):
        self._refuse("create_branch")

    def update_branch(self, *args, **kwargs):
        self._refuse("update_branch")

    def open_pr(self, *args, **kwargs):
        self._refuse("open_pr")

    def pr_state(self, *args, **kwargs):
        self._refuse("pr_state")

    def merge(self, *args, **kwargs):
        self._refuse("merge")

    def post_check(self, *args, **kwargs):
        self._refuse("post_check")

    def approve(self, *args, **kwargs):
        self._refuse("approve")

    def revoke_approval(self, *args, **kwargs):
        self._refuse("revoke_approval")

    def lookup_by_key(self, *args, **kwargs):
        self._refuse("lookup_by_key")

    def list_prs(self, *args, **kwargs):
        self._refuse("list_prs")

    def read_pr_comments(self, *args, **kwargs):
        self._refuse("read_pr_comments")

    def required_checks(self, *args, **kwargs):
        self._refuse("required_checks")

    def read_settings(self, *args, **kwargs):
        self._refuse("read_settings")

    def runs_for_commit(self, *args, **kwargs):
        self._refuse("runs_for_commit")

    def read_run(self, *args, **kwargs):
        self._refuse("read_run")

    def validate_delivery(self, *args, **kwargs):
        self._refuse("validate_delivery")


STUBS = {
    "StateService": UnimplementedStateService,
    "LeaseStore": UnimplementedLeaseStore,
    "ReceiptStore": UnimplementedReceiptStore,
    "AuthorityRegister": UnimplementedAuthorityRegister,
    "Ledger": UnimplementedLedger,
    "TrackerAdapter": UnimplementedTrackerAdapter,
    "CodeHost": UnimplementedCodeHost,
}


def stub(interface):
    """The refusing implementation of one interface."""
    return STUBS[interface]()


# ---------------------------------------------------------------------------
# CFG-1: the `data_policy` field, validated by the one engine (STO-7).
# ---------------------------------------------------------------------------

DATA_POLICY_FIELD = "data_policy"
DATA_POLICY_REQUIRED = ("scan", "fail_closed")

_ENGINE = None


def _engine_module():
    global _ENGINE
    if _ENGINE is None:
        import importlib.util
        path = os.path.join(_HERE, "scan_engine.py")
        spec = importlib.util.spec_from_file_location("_interfaces_scan_engine", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _ENGINE = module
    return _ENGINE


def validate_data_policy(policy):
    """Validate the CFG-1 `data_policy` object; return it normalized.

    One validator, not two: this calls S1b's engine so a project config and an
    outbound write cannot disagree about what a policy means.
    """
    if policy is None:
        raise InterfaceRefused("ProjectConfig", DATA_POLICY_FIELD, POLICY_REFUSED,
                               "the field is required (CFG-1)")
    if not isinstance(policy, dict):
        raise InterfaceRefused("ProjectConfig", DATA_POLICY_FIELD, POLICY_REFUSED,
                               "not an object")
    for name in DATA_POLICY_REQUIRED:
        if name not in policy:
            raise InterfaceRefused("ProjectConfig", DATA_POLICY_FIELD,
                                   POLICY_REFUSED, f"missing {name!r}")
    engine = _engine_module()
    try:
        return engine.validate_policy(dict(policy))
    except engine.PolicyRefused as exc:
        raise InterfaceRefused("ProjectConfig", DATA_POLICY_FIELD, POLICY_REFUSED,
                               str(exc)) from None


# ---------------------------------------------------------------------------
# The verbs whose signatures S9, P01 and P02 consume.
# ---------------------------------------------------------------------------

def init(config, *, state_root, role="governor"):
    """Onboard from config (OPS-1, CFG-1): create the store under the lock."""
    raise NotImplementedRefusal("Commands", "init", "P01",
                                "init's write path is P01; the verb is S9")


def reconcile(board, *, register_revision):
    """The CLO-4 board reconcile; P02 owns the ledger read it renders."""
    raise NotImplementedRefusal("Commands", "reconcile", "P02")


def next(snapshot, *, register_revision):  # noqa: A001 - the CLI verb's name
    """`next` names exactly one legal action (OPS-1); S9 owns the verb."""
    raise NotImplementedRefusal("Commands", "next", "S9")


def render_next(result):
    """The one action, rendered. S9 owns the wording; the shape is fixed here."""
    if not isinstance(result, NextAction):
        raise InterfaceRefused("Commands", "render_next", ARGUMENT_MISSING,
                               "next must name a NextAction")
    return f"{result.action}" + (f" {result.ticket_key}" if result.ticket_key else "")


def main(argv=None):  # pragma: no cover - inspection helper only
    """Print the frozen interface inventory as JSON."""
    import json
    print(json.dumps({
        "interfaces": {name: list(methods)
                       for name, methods in DOCUMENTED_REFUSALS.items()},
        "codes": list(CODES),
        "owners": STUB_OWNERS,
        "data_policy_field": DATA_POLICY_FIELD,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
