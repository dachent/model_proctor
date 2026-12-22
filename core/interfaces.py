#!/usr/bin/env python3
"""interfaces — the harness interfaces frozen at S2-IF (plan 4.3a, TRK-2).

Wave 2 implements these; this module is where their shape is decided, once.
Each interface has typed signatures, a list of refusal codes it may raise, and
a stub that **refuses every call** with `NotImplementedRefusal`. Nothing here
returns an empty list, a false, or a permissive default: a consumer that meets
an unimplemented call sees a typed refusal naming the package that owes it.

What is fixed here, and the requirement it carries:

  * the state-service request and answer (4.3a item 1): one JSON file per
    request under `spool/<sid>/`, an answer beside it, and a snapshot for the
    readers with its tick time;
  * `LeaseStore` (STO-2): a lease holds an owner id, its processes as a
    Windows pid plus creation time (4.3a item 6), a run-own temp directory and
    an end time; release matches the owner id, not file text;
  * `ReceiptStore` (LED-3): the #121 evidence fields, a differing-tree receipt
    rejected, and never a result supplied by the spool request;
  * `AuthorityRegister` (AUT-1, AUT-2, AUT-7): typed grants, owner holds with
    closed release predicates, relays, definitional rulings;
  * `TrackerAdapter` and `CodeHost` (TRK-2): the one interface each. S-PLN adds
    the conformance suite and the test-only fake; this module is not a second
    version of them, and S5 and S-PLN implement against it;
  * the CFG-1 `data_policy` field, validated by the one engine (STO-7);
  * the signatures of `init`, `reconcile` and `next` (OPS-1): S9 implements the
    verbs, P01 and P02 the reads they render.

Every code in `DOCUMENTED_REFUSALS` is what a caller may rely on. A refusal is
an `InterfaceRefused` carrying the interface, the call and the code, so a
consumer never has to parse a message.

Stdlib only, Python 3.10.
"""
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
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
SNAPSHOT_STALE = "snapshot_stale"
LOCK_HELD = "lock_held"
LEASE_HELD = "lease_held"
LEASE_NOT_HELD = "lease_not_held"
LEASE_INVALID = "lease_invalid"
RECEIPT_INCOMPLETE = "receipt_incomplete"
RECEIPT_TREE_MISMATCH = "receipt_tree_mismatch"
RECEIPT_SPOOL_SUPPLIED = "receipt_spool_supplied"
HOLD_PREDICATE_REQUIRED = "hold_predicate_required"
PREDICATE_EXPRESSION = "predicate_expression_refused"
GRANT_MISSING = "grant_missing"
GRANT_EXPIRED = "grant_expired"
MEASUREMENT_UNREGISTERED = "measurement_unregistered"
MEASUREMENT_NOT_DISCRIMINATING = "measurement_not_discriminating"
ADJUDICATION_OPEN = "adjudication_open"
USAGE_UNKNOWN = "usage_unknown"
POLICY_REFUSED = "policy_refused"
ADAPTER_REFUSED = "adapter_refused"
ADAPTER_UNKNOWN = "adapter_unknown"
TRANSCRIPT_NOT_APPROVAL = "transcript_is_not_an_approval"
SCHEMA_REFUSED = "schema_refused"
INCIDENTS_UNMIGRATED = "incidents_unmigrated"

CODES = (
    NOT_IMPLEMENTED, ARGUMENT_MISSING, REQUEST_INVALID, STALE_REVISION,
    DUPLICATE_EVENT, ILLEGAL_TRANSITION, SPOOL_UNREADABLE, SNAPSHOT_STALE,
    LOCK_HELD, LEASE_HELD, LEASE_NOT_HELD, LEASE_INVALID, RECEIPT_INCOMPLETE,
    RECEIPT_TREE_MISMATCH, RECEIPT_SPOOL_SUPPLIED, HOLD_PREDICATE_REQUIRED,
    PREDICATE_EXPRESSION, GRANT_MISSING, GRANT_EXPIRED, MEASUREMENT_UNREGISTERED,
    MEASUREMENT_NOT_DISCRIMINATING, ADJUDICATION_OPEN, USAGE_UNKNOWN,
    POLICY_REFUSED, ADAPTER_REFUSED, ADAPTER_UNKNOWN, TRANSCRIPT_NOT_APPROVAL,
    SCHEMA_REFUSED, INCIDENTS_UNMIGRATED,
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

    A number that has been reused is another process. An unknown creation time
    never compares equal, so "alive or unreadable = held" stays the caller's
    rule and a guess can never release a lease.
    """
    pid: int
    created_at: Optional[str] = None

    @classmethod
    def current(cls):
        return cls(pid=os.getpid(), created_at=process_creation_time(os.getpid()))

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
    """One request file (4.3a item 1)."""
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
    """What `status`, `next` and `doctor` read (4.3a item 1).

    `stale` is True after two ticks without a write; a missing or unreadable
    snapshot is stale with a reason, never a healthy empty board.
    """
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
    note: Optional[str] = None


@dataclass(frozen=True)
class Receipt:
    """The #121 evidence fields (LED-3)."""
    receipt_id: str
    ticket_key: str
    acceptance_item: str
    assignment_id: str
    provider_kind: str
    provider_id: str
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
                       "provider_id", "input_hash", "artifact_hash", "tree_hash",
                       "observed_tree_hash", "terminal_status", "verified_tree",
                       "issued_by", "issued_at")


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
    consumed_at: Optional[str] = None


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
    """AUT-7: candidates, a discriminating measurement, and a condition state."""
    ruling_id: str
    question: str
    owner_verbatim: str
    candidates: Tuple[str, ...] = ()
    condition_text: Optional[str] = None
    condition_state: str = "OPEN"
    chosen_candidate: Optional[str] = None
    measurement_script: Optional[str] = None
    measurement_script_sha256: Optional[str] = None


@dataclass(frozen=True)
class TicketView:
    key: str
    state: str
    revision: int
    title: Optional[str] = None
    plan_locator: Optional[str] = None
    plan_digest: Optional[str] = None


@dataclass(frozen=True)
class PrView:
    repo: str
    number: int
    head_sha: str
    state: str
    mergeable: Optional[bool] = None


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

        Refuses STALE_REVISION (the request carries a register revision older
        than the service's), REQUEST_INVALID, SPOOL_UNREADABLE.
        """

    def snapshot(self) -> Snapshot:
        """The governor's last tick snapshot; STALE after two ticks."""


@runtime_checkable
class LeaseStore(Protocol):
    def acquire(self, kind: str, scope: str, owner_id: str,
                processes: Sequence[ProcessIdentity], ttl_seconds: int,
                tmp_dir: Optional[str] = None) -> Lease:
        """Take a lease; LEASE_HELD when a live holder exists, LEASE_INVALID."""

    def release(self, lease_id: str, owner_id: str) -> Lease:
        """Release by owner id; LEASE_NOT_HELD when the caller is not it."""

    def held(self, scope: Optional[str] = None) -> List[Lease]:
        """Held leases, never None; [] is a legitimate answer."""

    def reclaim(self, lease_id: str, live: Sequence[ProcessIdentity]) -> Lease:
        """Reclaim an expired lease only when no process is alive or unreadable."""


@runtime_checkable
class ReceiptStore(Protocol):
    def issue(self, receipt: Receipt) -> Receipt:
        """Write a receipt the governor observed (LED-3).

        RECEIPT_INCOMPLETE for a missing evidence field, RECEIPT_SPOOL_SUPPLIED
        when the result came from a spool request, RECEIPT_TREE_MISMATCH when
        the verified tree is not the tree the governor saw.
        """

    def read(self, receipt_id: str) -> Receipt:
        """One receipt; RECEIPT_INCOMPLETE when it does not exist."""

    def validate(self, receipt_id: str, tree_hash: str) -> Receipt:
        """The receipt only when it is for this tree; RECEIPT_TREE_MISMATCH."""


@runtime_checkable
class AuthorityRegister(Protocol):
    def revision(self) -> int:
        """The register revision a request must carry (LED-2)."""

    def grants(self, scope: str, at: Optional[str] = None) -> List[Grant]:
        """Live grants for a scope; [] is legitimate."""

    def require_grant(self, scope: str, at: Optional[str] = None) -> Grant:
        """The one grant that authorises this action.

        GRANT_MISSING, GRANT_EXPIRED; a consumed grant does not pass a second
        action.
        """

    def place_hold(self, scope: str, reason: str, source_id: str,
                   predicates: Sequence[HoldPredicate]) -> Hold:
        """HOLD_PREDICATE_REQUIRED for no predicate, PREDICATE_EXPRESSION for
        anything outside the closed vocabulary."""

    def evaluate_hold(self, hold_id: str, facts: Dict[str, Any]) -> Hold:
        """Evaluate the typed predicates; a hold releases only when all are met."""

    def record_definitional(self, ruling: DefinitionalRuling) -> DefinitionalRuling:
        """MEASUREMENT_UNREGISTERED, MEASUREMENT_NOT_DISCRIMINATING."""

    def decide_definitional(self, ruling_id: str, candidate: str,
                            source_id: str) -> DefinitionalRuling:
        """ADJUDICATION_OPEN while the condition is unmet."""


@runtime_checkable
class TrackerAdapter(Protocol):
    """TRK-2: one interface; S-PLN owns its conformance suite and fake."""

    def read_ticket(self, key: str) -> TicketView:
        """ARGUMENT_MISSING on an empty key; ADAPTER_UNKNOWN is a refusal."""

    def list_ready(self, query: Dict[str, Any]) -> List[TicketView]:
        """Readiness from the dependency graph; a 403/404 is blocked, not ready."""

    def comment(self, key: str, body: str, intent_key: str) -> Delivery:
        """Every outbound write carries `bvh:<intent id>` (LED-4, 4.3a item 7)."""

    def transition(self, key: str, state: str, source_id: str,
                   intent_key: str) -> Delivery:
        """ILLEGAL_TRANSITION for a state outside the ticket vocabulary."""

    def validate_delivery(self, key: str, expected: Delivery) -> Delivery:
        """CLO-1/MRG-1: written, read back, and the same object."""


@runtime_checkable
class CodeHost(Protocol):
    """TRK-2: PR state, the run for a commit, merge state, delivery."""

    def pr_state(self, repo: str, number: int) -> PrView:
        """ARGUMENT_MISSING on an empty repo or number; ADAPTER_UNKNOWN otherwise."""

    def runs_for_commit(self, repo: str, sha: str) -> List[Dict[str, Any]]:
        """Every run for exactly this commit; [] is legitimate for a commit with
        no run, and that is not a pass."""

    def merge_state(self, repo: str, number: int) -> Dict[str, Any]:
        """Mergeable, merged, and the merged head the host recorded."""

    def validate_delivery(self, repo: str, number: int,
                          expected: Delivery) -> Delivery:
        """CLO-2: the remote branch and PR at the commit the lane verified."""


DOCUMENTED_REFUSALS = {
    "StateService": {
        "submit": (STALE_REVISION, REQUEST_INVALID, SPOOL_UNREADABLE,
                   NOT_IMPLEMENTED),
        "snapshot": (SNAPSHOT_STALE, SPOOL_UNREADABLE, NOT_IMPLEMENTED),
    },
    "LeaseStore": {
        "acquire": (LEASE_HELD, LEASE_INVALID, ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "release": (LEASE_NOT_HELD, ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "held": (NOT_IMPLEMENTED,),
        "reclaim": (LEASE_NOT_HELD, ARGUMENT_MISSING, NOT_IMPLEMENTED),
    },
    "ReceiptStore": {
        "issue": (RECEIPT_INCOMPLETE, RECEIPT_TREE_MISMATCH, RECEIPT_SPOOL_SUPPLIED,
                  NOT_IMPLEMENTED),
        "read": (RECEIPT_INCOMPLETE, ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "validate": (RECEIPT_TREE_MISMATCH, RECEIPT_INCOMPLETE, ARGUMENT_MISSING,
                     NOT_IMPLEMENTED),
    },
    "AuthorityRegister": {
        "revision": (NOT_IMPLEMENTED,),
        "grants": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "require_grant": (GRANT_MISSING, GRANT_EXPIRED, ARGUMENT_MISSING,
                          NOT_IMPLEMENTED),
        "place_hold": (HOLD_PREDICATE_REQUIRED, PREDICATE_EXPRESSION,
                       ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "evaluate_hold": (ARGUMENT_MISSING, NOT_IMPLEMENTED),
        "record_definitional": (MEASUREMENT_UNREGISTERED,
                                MEASUREMENT_NOT_DISCRIMINATING, NOT_IMPLEMENTED),
        "decide_definitional": (ADJUDICATION_OPEN, ARGUMENT_MISSING,
                                NOT_IMPLEMENTED),
    },
    "TrackerAdapter": {
        "read_ticket": (ARGUMENT_MISSING, ADAPTER_UNKNOWN, ADAPTER_REFUSED,
                        NOT_IMPLEMENTED),
        "list_ready": (ADAPTER_UNKNOWN, ADAPTER_REFUSED, NOT_IMPLEMENTED),
        "comment": (ARGUMENT_MISSING, ADAPTER_UNKNOWN, ADAPTER_REFUSED,
                    NOT_IMPLEMENTED),
        "transition": (ARGUMENT_MISSING, ILLEGAL_TRANSITION, ADAPTER_UNKNOWN,
                       NOT_IMPLEMENTED),
        "validate_delivery": (ARGUMENT_MISSING, ADAPTER_UNKNOWN,
                              NOT_IMPLEMENTED),
    },
    "CodeHost": {
        "pr_state": (ARGUMENT_MISSING, ADAPTER_UNKNOWN, ADAPTER_REFUSED,
                     NOT_IMPLEMENTED),
        "runs_for_commit": (ARGUMENT_MISSING, ADAPTER_UNKNOWN, NOT_IMPLEMENTED),
        "merge_state": (ARGUMENT_MISSING, ADAPTER_UNKNOWN, NOT_IMPLEMENTED),
        "validate_delivery": (ARGUMENT_MISSING, ADAPTER_UNKNOWN,
                              NOT_IMPLEMENTED),
    },
}

# Which wave-2 package owes each interface. The stub names its owner.
STUB_OWNERS = {
    "StateService": "P01",
    "LeaseStore": "P05",
    "ReceiptStore": "P04",
    "AuthorityRegister": "P07",
    "TrackerAdapter": "S-PLN",
    "CodeHost": "S5",
}

INTERFACE_METHODS = {name: tuple(methods) for name, methods in
                     DOCUMENTED_REFUSALS.items()}

# The vocabulary an adapter's transition() speaks: the same closed ticket list,
# so a tracker write cannot invent a state the ledger does not have.
TICKET_STATES = state_schema.TICKET_STATES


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

    def release(self, *args, **kwargs):
        self._refuse("release")

    def held(self, *args, **kwargs):
        self._refuse("held")

    def reclaim(self, *args, **kwargs):
        self._refuse("reclaim")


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

    def grants(self, *args, **kwargs):
        self._refuse("grants")

    def require_grant(self, *args, **kwargs):
        self._refuse("require_grant")

    def place_hold(self, *args, **kwargs):
        self._refuse("place_hold")

    def evaluate_hold(self, *args, **kwargs):
        self._refuse("evaluate_hold")

    def record_definitional(self, *args, **kwargs):
        self._refuse("record_definitional")

    def decide_definitional(self, *args, **kwargs):
        self._refuse("decide_definitional")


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

    def validate_delivery(self, *args, **kwargs):
        self._refuse("validate_delivery")


class UnimplementedCodeHost(_Unimplemented):
    interface = "CodeHost"

    def pr_state(self, *args, **kwargs):
        self._refuse("pr_state")

    def runs_for_commit(self, *args, **kwargs):
        self._refuse("runs_for_commit")

    def merge_state(self, *args, **kwargs):
        self._refuse("merge_state")

    def validate_delivery(self, *args, **kwargs):
        self._refuse("validate_delivery")


STUBS = {
    "StateService": UnimplementedStateService,
    "LeaseStore": UnimplementedLeaseStore,
    "ReceiptStore": UnimplementedReceiptStore,
    "AuthorityRegister": UnimplementedAuthorityRegister,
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
    """Onboard from config (OPS-1, CFG-1): create the store under the lock.

    S9 owns the verb; P01 owns the write path. Until then this refuses rather
    than returning a report that claims a store exists.
    """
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
