#!/usr/bin/env python3
"""contract_suite — what a consumer runs against any implementation.

The interfaces in `core/interfaces.py` are only an interface if a second party
can check an implementation against them. This module is that check. A consumer
calls one function per interface:

    from contract_suite import check_interface
    check_interface(self, "ReceiptStore", MyReceiptStore(), expect="implemented")

Four things are checked, and each can fail:

  1. the method set is the documented set;
  2. a call with valid arguments **returns the declared type**: `CALLS` must
     succeed, so an adapter that refuses every call as `adapter_unknown` fails;
  3. every documented invalid call refuses with a code the interface lists, and
     every documented code has a case or a scenario that provokes it;
  4. stateful scenarios — one per rule a real implementation owes (a release
     that frees, a second holder refused, an unexpired lease not reclaimed, a
     grant consumed once, predicates that are only met when their facts are,
     a ledger's revision rule). Each scenario runs on a **fresh implementation**
     (D3), so one scenario cannot pass on state another left behind.

`expect="implemented"` fails on `not_implemented` anywhere, and a refusal from a
`CALLS` entry is a failure. `expect="stub"` is the mode for the unimplemented
stubs: every call must raise `not_implemented` naming its package, and nothing
may return.

Stdlib only, Python 3.10.
"""
import hashlib
import os
import re
import sqlite3
import sys
from typing import Any, Callable, Dict, List, NamedTuple, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402


# The one thing an implementation is allowed to have before the suite runs: the
# base branch it builds on and a second commit, one blob, one run, and one
# ticket. `contract_seed()` supplies them; everything else a success call needs
# it creates through the interface. A call that cannot be satisfied without a
# seed the implementation did not declare **fails**, never skips silently.
# Which package owes each interface. The stub names its owner.
SEED_DEFAULTS = {"base_ref": "integration/s1", "ticket_key": "PROJ-1",
                 "repo": "example/repo"}
# The optional half of the seed, for the rules a fixture has to have a shape for
# (PLN-2, TRK-1, CFG-2, MRG-1, PLN-4): `planless_key` (a ticket whose home holds
# no plan: read_plan answers it empty, and the first publish uses that version),
# `board_keys` and `open_keys` (a selection that mixes finished tickets between
# the open ones, and the keys among them that are not finished: the board the
# adapter offers, filter before paging), `cycle_keys` (two or more tickets whose
# dependencies close a cycle, which the board offers and readiness refuses),
# `tracker_settings` and `host_settings` ({name: state}, and {ref: {name: state}})
# the platform states, `field_name` (the ticket field `set_field` writes;
# "assignment" when absent), and `run_ids`/`run_commit` (two or more runs of one
# commit, in the order the host answers them). A scenario that needs one of them
# and does not find it fails, never skips: a conformance run that proves nothing is
# the failure this suite exists to prevent.
#
# A selection is read page by page: the query carries `page` (from 1) and
# `page_size`, and the reader goes on until a page comes back **empty**. A short
# page is not the end (a server may cap the size below what was asked); a
# repeated page, a page with nothing new, or `MAX_PAGES` reached is
# pagination_unverified and never an order (TRK-1).


class SkipCall(Exception):
    """This success call needs a seed the implementation did not declare.

    A consumer runs the suite in `implemented` mode, and there a skip is a
    **failure**: an implementation that cannot answer a success call is not
    compliant, and a silent skip would hide it. The only mode where a skip is
    tolerated is `stub`, and stubs refuse every call anyway.
    """


def seed_values(impl):
    hook = getattr(impl, "contract_seed", None)
    values = dict(SEED_DEFAULTS)
    if callable(hook):
        values.update(hook() or {})
    return values


class ContractError(AssertionError):
    """An implementation failed the contract; the message names the point."""


class Case(NamedTuple):
    interface: str
    method: str
    args: Tuple[Any, ...]
    codes: Tuple[str, ...]
    why: str


class Call(NamedTuple):
    interface: str
    method: str
    args: Any                 # a tuple, or prepare(impl) -> tuple
    returns: type
    prepare: Any = None       # sets up the state this call needs, on `impl`


class Scenario(NamedTuple):
    interface: str
    name: str
    run: Callable[[Any], None]
    codes: Tuple[str, ...]


def _request(**overrides):
    values = {"request_id": "REQ-1", "sid": "sid-1", "verb": "status",
              "register_revision": 1}
    values.update(overrides)
    return ifc.StateRequest(**values)


def _receipt(**overrides):
    values = {
        "receipt_id": "R-1", "ticket_key": "PROJ-1", "acceptance_item": "row 16",
        "assignment_id": "A-1", "provider_kind": "session", "provider_id": "sid",
        "origin": "governor", "input_hash": "in", "artifact_hash": "art",
        "tree_hash": "tree", "observed_tree_hash": "tree",
        "terminal_status": "passed", "verified_tree": "tree",
        "issued_by": "governor", "issued_at": "2026-12-21T00:00:00",
        "usage_state": "unknown", "evidence_hash": "ev",
    }
    values.update(overrides)
    return ifc.Receipt(**values)


def _event(**overrides):
    values = {"event_id": "EV-1", "kind": "state", "entity_type": "ticket",
              "entity_id": "PROJ-1", "at": "2026-12-21T00:00:00"}
    values.update(overrides)
    return ifc.Event(**values)


def _grant(**overrides):
    values = {"grant_id": "G-1", "scope": "merge", "state": "active",
              "source_id": "github:comment:1", "source_kind": "owner_comment"}
    values.update(overrides)
    return ifc.Grant(**values)


def _ruling(**overrides):
    values = {"ruling_id": "RU-1", "kind": "directive", "text": "do the thing",
              "text_hash": "h", "source_id": "github:comment:1", "author_kind": "owner"}
    values.update(overrides)
    return ifc.Ruling(**values)


def _measurement(**overrides):
    values = {"measurement_id": "M-1", "definitional_id": "D-1", "attempt_no": 1,
              "script_path": "scripts/measure.py", "script_sha256": "abc",
              "script_commit": "0" * 40, "run_by": "governor",
              "started_at": "2026-12-21T00:00:00",
              "ended_at": "2026-12-21T00:01:00", "discriminating": True,
              "results": {"a": 1, "b": 2}}
    values.update(overrides)
    return ifc.Measurement(**values)


def _plan(**overrides):
    values = {"locator": "comment:1", "digest": "d", "version": "v1"}
    values.update(overrides)
    return ifc.PlanView(**values)


# What publish_plan takes as its expected_version for a first publish: the
# version a home that holds no plan answers with. An adapter is free to answer
# another token; the suite takes whatever `read_plan` gives it.
FIRST_VERSION = ""


CASES: Tuple[Case, ...] = (
    # --- StateService
    Case("StateService", "submit", (_request(register_revision=-1),),
         (ifc.STALE_REVISION,), "a request may not carry a negative revision"),
    Case("StateService", "submit", (_request(verb=""),), (ifc.REQUEST_INVALID,),
         "a request without a verb is not a request"),
    Case("StateService", "submit", (_request(payload={"x": object()}),),
         (ifc.SPOOL_UNREADABLE,), "a request that cannot be written refuses"),
    # --- LeaseStore
    Case("LeaseStore", "acquire", ("suite", "", "run-1", (), 60, None),
         (ifc.LEASE_INVALID, ifc.ARGUMENT_MISSING), "a lease with no scope"),
    Case("LeaseStore", "acquire", ("widget", "scope-1", "run-1", (), 60, None),
         (ifc.LEASE_INVALID,), "a lease kind outside the closed list"),
    Case("LeaseStore", "acquire", ("suite", "scope-1", "", (), 60, None),
         (ifc.ARGUMENT_MISSING,), "a lease names its owner"),
    Case("LeaseStore", "add_process", ("", ifc.ProcessIdentity(1, "1"), None),
         (ifc.ARGUMENT_MISSING,), "add_process names the lease"),
    Case("LeaseStore", "add_process",
         ("L-1", ifc.ProcessIdentity(-1), "a pid that is not a process"),
         (ifc.LEASE_INVALID, ifc.LEASE_NOT_HELD),
         "a pid that is not a process is invalid, not a live child"),
    Case("LeaseStore", "release", ("", "run-1", None), (ifc.ARGUMENT_MISSING,),
         "release names the lease"),
    Case("LeaseStore", "release", ("no-such-lease", "run-1", None),
         (ifc.LEASE_NOT_HELD,), "an unknown lease is not the caller's"),
    Case("LeaseStore", "add_process",
         ("no-such-lease", ifc.ProcessIdentity(1, "1"), None),
         (ifc.LEASE_NOT_HELD,), "an unknown lease holds no process"),
    Case("LeaseStore", "reclaim", ("no-such-lease", ()), (ifc.LEASE_NOT_HELD,),
         "an unknown lease cannot be reclaimed"),
    Case("LeaseStore", "reclaim", ("", ()), (ifc.ARGUMENT_MISSING,),
         "reclaim names the lease"),
    Case("LeaseStore", "release_overdue", ("no-such-lease", "lead", "expired", ()),
         (ifc.LEASE_NOT_HELD,), "an unknown lease is not the lead's to release"),
    Case("LeaseStore", "release_overdue", ("L-1", "", "expired", ()),
         (ifc.ARGUMENT_MISSING,), "the lead is named"),
    Case("LeaseStore", "acquire_remote_write", ("", "run-1",
                                                (ifc.ProcessIdentity(1, "1"),), 60),
         (ifc.LEASE_INVALID, ifc.ARGUMENT_MISSING), "a repo key is required"),
    Case("LeaseStore", "acquire_slot", ("", "sid", None, 60),
         (ifc.ARGUMENT_MISSING,), "a slot names its lane"),
    Case("LeaseStore", "release_slot", ("", "sid"), (ifc.ARGUMENT_MISSING,),
         "a slot release names the slot"),
    Case("LeaseStore", "release_slot", ("no-such-slot", "sid"),
         (ifc.LEASE_NOT_HELD,), "a slot only its holder releases"),
    Case("LeaseStore", "overdue", ("yesterday",), (ifc.LEASE_INVALID,),
         "an overdue scan names its time in the one UTC shape"),
    Case("LeaseStore", "overdue", (None, -1), (ifc.ARGUMENT_MISSING,),
         "an overdue scan names a non-negative grace"),
    # --- ReceiptStore
    Case("ReceiptStore", "issue", (_receipt(artifact_hash=""),),
         (ifc.RECEIPT_INCOMPLETE,), "an evidence field may not be empty"),
    Case("ReceiptStore", "issue",
         (_receipt(tree_hash="a", observed_tree_hash="b"),),
         (ifc.RECEIPT_TREE_MISMATCH,), "a receipt is for the tree it observed"),
    Case("ReceiptStore", "issue", (_receipt(origin="spool"),),
         (ifc.RECEIPT_SPOOL_SUPPLIED,), "a spool request never supplies one"),
    Case("ReceiptStore", "issue", (_receipt(origin="somewhere"),),
         (ifc.RECEIPT_ORIGIN_UNKNOWN,), "the origin is a closed list"),
    Case("ReceiptStore", "issue", (_receipt(verified_tree="other"),),
         (ifc.RECEIPT_TREE_MISMATCH,), "a passed receipt verifies its own tree"),
    Case("ReceiptStore", "read", ("",), (ifc.ARGUMENT_MISSING,),
         "read names the receipt"),
    Case("ReceiptStore", "read", ("no-such-receipt",), (ifc.RECEIPT_INCOMPLETE,),
         "an absent receipt is refused, not None"),
    Case("ReceiptStore", "validate", ("", "tree"),
         (ifc.ARGUMENT_MISSING,), "validate names the receipt"),
    Case("ReceiptStore", "validate", ("no-such-receipt", "tree"),
         (ifc.RECEIPT_INCOMPLETE,), "an absent receipt is refused"),
    # --- AuthorityRegister
    Case("AuthorityRegister", "record_ruling", (_ruling(ruling_id=""),),
         (ifc.ARGUMENT_MISSING,), "a ruling has an id"),
    Case("AuthorityRegister", "record_ruling",
         (_ruling(ruling_id="RU-T", source_id="prompt:1"),),
         (ifc.TRANSCRIPT_NOT_APPROVAL,), "a transcript is not an owner channel"),
    Case("AuthorityRegister", "record_grant",
         (_grant(source_kind="relay", relay_session="s", relay_seq=1),),
         (ifc.GRANT_RELAY_ACTIVE,), "a relay grant approves nothing"),
    Case("AuthorityRegister", "record_grant",
         (_grant(source_kind="user_message", source_id="transcript"),),
         (ifc.TRANSCRIPT_NOT_APPROVAL,), "a transcript is not an approval"),
    Case("AuthorityRegister", "record_grant", (_grant(grant_id=""),),
         (ifc.ARGUMENT_MISSING,), "a grant has an id and a scope"),
    Case("AuthorityRegister", "record_relay",
         (ifc.Relay("", "s", "s", 1, "r", "t", "h"),),
         (ifc.ARGUMENT_MISSING,), "a relay has an id"),
    Case("AuthorityRegister", "grants", ("",), (ifc.ARGUMENT_MISSING,),
         "grants names its scope"),
    Case("AuthorityRegister", "require_grant", ("",), (ifc.ARGUMENT_MISSING,),
         "a grant is required for a named scope"),
    Case("AuthorityRegister", "require_grant", ("no-such-scope",),
         (ifc.GRANT_MISSING,), "a scope with no grant has none"),
    Case("AuthorityRegister", "consume_grant", ("", "action", "ev"),
         (ifc.ARGUMENT_MISSING,), "a consume names its grant"),
    Case("AuthorityRegister", "consume_grant", ("no-such-grant", "action", "ev"),
         (ifc.GRANT_MISSING,), "an unknown grant is refused"),
    Case("AuthorityRegister", "place_hold", ("s1", "reason", "github:comment:1", ()),
         (ifc.HOLD_PREDICATE_REQUIRED,), "a hold with no release predicate"),
    Case("AuthorityRegister", "place_hold",
         ("s1", "reason", "github:comment:1", (ifc.HoldPredicate(predicate_type="expression"),)),
         (ifc.PREDICATE_EXPRESSION,), "a free expression is not a predicate"),
    Case("AuthorityRegister", "place_hold", ("", "reason", "github:comment:1",
                                             (ifc.HoldPredicate("time", due_at="t"),)),
         (ifc.ARGUMENT_MISSING,), "a hold names its scope"),
    Case("AuthorityRegister", "evaluate_hold", ("no-such-hold", {}),
         (ifc.ARGUMENT_MISSING,), "an unknown hold is refused"),
    Case("AuthorityRegister", "release_hold", ("no-such-hold", "", ""),
         (ifc.ARGUMENT_MISSING,), "a release names its reason and source"),
    Case("AuthorityRegister", "record_definitional",
         (ifc.DefinitionalRuling("D-1", "q", "the rule",
                                 candidates=("a", "b")),),
         (ifc.MEASUREMENT_UNREGISTERED,), "no registered measurement script"),
    Case("AuthorityRegister", "record_definitional",
         (ifc.DefinitionalRuling("", "q", "the rule", candidates=("a",),
                                 measurement_script="s.py",
                                 measurement_script_sha256="abc",
                                 measurement_script_commit="c"),),
         (ifc.ARGUMENT_MISSING,), "a definitional ruling has an id"),
    Case("AuthorityRegister", "record_measurement",
         (_measurement(results={"a": 1, "b": 1}),),
         (ifc.MEASUREMENT_NOT_DISCRIMINATING,),
         "one result for every candidate is refused"),
    Case("AuthorityRegister", "record_measurement",
         (_measurement(ended_at=None, refused_reason=None),),
         (ifc.MEASUREMENT_REFUSED,), "a run that never ended is not a result"),
    Case("AuthorityRegister", "record_measurement",
         (_measurement(measurement_id=""),), (ifc.ARGUMENT_MISSING,),
         "a measurement has an id"),
    Case("AuthorityRegister", "record_condition_met", ("no-such-ruling", "", ""),
         (ifc.ARGUMENT_MISSING,), "a condition has its time and evidence"),
    Case("AuthorityRegister", "decide_definitional", ("R-1", "", "github:comment:1"),
         (ifc.ARGUMENT_MISSING,), "a decision names its candidate"),
    # --- Ledger
    Case("Ledger", "append", (None, _event(event_id=""), 0),
         (ifc.ARGUMENT_MISSING,), "an event has an id"),
    Case("Ledger", "append", (None, _event(state_from="DONE", state_to="CODING"), 0),
         (ifc.ILLEGAL_TRANSITION,), "the closed ticket vocabulary refuses it"),
    Case("Ledger", "events", ("", "PROJ-1"), (ifc.ARGUMENT_MISSING,),
         "events names its entity"),
    # --- TrackerAdapter
    Case("TrackerAdapter", "read_ticket", ("",), (ifc.ARGUMENT_MISSING,),
         "a ticket is read by key"),
    Case("TrackerAdapter", "list_ready", ({},), (ifc.ADAPTER_UNKNOWN,),
         "a query with no selection is not readable"),
    Case("TrackerAdapter", "comment", ("", "body", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a comment names its ticket"),
    Case("TrackerAdapter", "comment", ("PROJ-1", "body", ""),
         (ifc.INTENT_KEY_REQUIRED,), "every outbound write carries its key"),
    Case("TrackerAdapter", "transition", ("PROJ-1", "MERGED", "github:comment:1", "bvh:x"),
         (ifc.ILLEGAL_TRANSITION,), "the closed ticket vocabulary"),
    Case("TrackerAdapter", "transition", ("PROJ-1", "REVIEW", "github:comment:1", ""),
         (ifc.INTENT_KEY_REQUIRED,), "a transition carries its key"),
    Case("TrackerAdapter", "transition", ("", "REVIEW", "github:comment:1", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a transition names its ticket"),
    Case("TrackerAdapter", "lookup_by_key", ("",), (ifc.ARGUMENT_MISSING,),
         "a lookup names its key"),
    Case("TrackerAdapter", "lookup_by_key", ("bvh:no-such",),
         (ifc.KEY_LOOKUP_MISSING,), "a key the remote does not carry"),
    Case("TrackerAdapter", "read_comments", ("",), (ifc.ARGUMENT_MISSING,),
         "comments are read for a ticket"),
    Case("TrackerAdapter", "publish_plan", ("PROJ-1", _plan(), "v1", ""),
         (ifc.INTENT_KEY_REQUIRED,), "publishing carries its key"),
    Case("TrackerAdapter", "publish_plan", ("", _plan(), "v1", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "publishing names its ticket"),
    Case("TrackerAdapter", "read_plan", ("",), (ifc.ARGUMENT_MISSING,),
         "a plan is read by ticket"),
    Case("TrackerAdapter", "read_plan", ("PROJ-404",), (ifc.ADAPTER_UNKNOWN,),
         "an unknown ticket is not an empty home"),
    Case("TrackerAdapter", "set_field", ("", "assignment", "v", "v1", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a field write names its ticket"),
    Case("TrackerAdapter", "set_field", ("PROJ-1", "", "v", "v1", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a field write names its field"),
    Case("TrackerAdapter", "set_field", ("PROJ-1", "assignment", "", "v1", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a field write names its value"),
    Case("TrackerAdapter", "set_field", ("PROJ-1", "assignment", "v", "v1", ""),
         (ifc.INTENT_KEY_REQUIRED,), "a field write carries its key"),
    Case("TrackerAdapter", "read_field", ("", "assignment"),
         (ifc.ARGUMENT_MISSING,), "a field is read by ticket"),
    Case("TrackerAdapter", "read_field", ("PROJ-1", ""),
         (ifc.ARGUMENT_MISSING,), "a field is read by name"),
    Case("TrackerAdapter", "validate_delivery", ("PROJ-1", None),
         (ifc.ARGUMENT_MISSING,), "a delivery is validated against something"),
    # --- CodeHost
    Case("CodeHost", "read_head", ("",), (ifc.ARGUMENT_MISSING,),
         "a head is read by ref"),
    Case("CodeHost", "tree_of", ("",), (ifc.ARGUMENT_MISSING,),
         "a tree is read by revision"),
    Case("CodeHost", "read_blob", ("rev", ""), (ifc.ARGUMENT_MISSING,),
         "a blob is read by path"),
    Case("CodeHost", "compare", ("", "head"), (ifc.ARGUMENT_MISSING,),
         "a compare names its base"),
    Case("CodeHost", "create_branch", ("topic", "rev", ""),
         (ifc.INTENT_KEY_REQUIRED,), "creating a branch carries its key"),
    Case("CodeHost", "create_branch", ("", "rev", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a branch has a name"),
    Case("CodeHost", "update_branch", ("topic", "rev", "old", ""),
         (ifc.INTENT_KEY_REQUIRED,), "updating a branch carries its key"),
    Case("CodeHost", "update_branch", ("no-such-branch", "rev", "old", "bvh:x"),
         (ifc.BRANCH_MISSING,), "an unknown branch cannot be moved"),
    Case("CodeHost", "update_branch", ("", "rev", "old", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "an update names its branch"),
    Case("CodeHost", "open_pr", ("", "base", "t", "b", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a PR names its head ref"),
    Case("CodeHost", "open_pr", ("topic", "base", "t", "b", ""),
         (ifc.INTENT_KEY_REQUIRED,), "opening a PR carries its key"),
    Case("CodeHost", "pr_state", ("",), (ifc.ARGUMENT_MISSING,),
         "a PR is read by number"),
    Case("CodeHost", "pr_state", (0,), (ifc.ARGUMENT_MISSING,),
         "a PR number is positive"),
    Case("CodeHost", "pr_state", (99,), (ifc.ADAPTER_UNKNOWN,),
         "an unknown PR is refused"),
    Case("CodeHost", "merge", (1, "", "base", "m", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a merge names its expected head"),
    Case("CodeHost", "merge", (1, "head", "base", "m", ""),
         (ifc.INTENT_KEY_REQUIRED,), "a merge carries its key"),
    Case("CodeHost", "merge", (1, "head", "", "m", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a merge names its expected base"),
    Case("CodeHost", "post_check", ("sha", "name", "bogus", "s", "bvh:x"),
         (ifc.CHECK_REFUSED,), "a check state outside the list"),
    Case("CodeHost", "post_check", ("sha", "name", "success", "s", ""),
         (ifc.INTENT_KEY_REQUIRED,), "a check carries its key"),
    Case("CodeHost", "post_check", ("", "name", "success", "s", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a check names its commit"),
    Case("CodeHost", "approve", (1, "head", ""), (ifc.INTENT_KEY_REQUIRED,),
         "an approval carries its key"),
    Case("CodeHost", "approve", (0, "head", "bvh:x"), (ifc.ARGUMENT_MISSING,),
         "an approval names its PR"),
    Case("CodeHost", "revoke_approval", (1, ""), (ifc.INTENT_KEY_REQUIRED,),
         "a revoke carries its key"),
    Case("CodeHost", "revoke_approval", (0, "bvh:x"), (ifc.ARGUMENT_MISSING,),
         "a revoke names its PR"),
    Case("CodeHost", "lookup_by_key", ("",), (ifc.ARGUMENT_MISSING,),
         "a lookup names its key"),
    Case("CodeHost", "lookup_by_key", ("bvh:no-such",),
         (ifc.KEY_LOOKUP_MISSING,), "a key the host does not carry"),
    Case("CodeHost", "list_prs", ("",), (ifc.ARGUMENT_MISSING,),
         "open PRs are listed by base"),
    Case("CodeHost", "read_pr_comments", (0,), (ifc.ARGUMENT_MISSING,),
         "comments are read for a PR"),
    Case("CodeHost", "required_checks", ("",), (ifc.ARGUMENT_MISSING,),
         "required checks are read by ref"),
    Case("CodeHost", "read_settings", ("",), (ifc.ARGUMENT_MISSING,),
         "settings are read for a ref"),
    Case("CodeHost", "read_settings", ("refs/heads/no-such-ref",),
         (ifc.ADAPTER_UNKNOWN,), "a ref nobody can read is not unfettered"),
    Case("CodeHost", "runs_for_commit", ("example/repo", ""),
         (ifc.ARGUMENT_MISSING,), "a run is read for a commit"),
    Case("CodeHost", "read_run", ("",), (ifc.ARGUMENT_MISSING,),
         "a run is read by id"),
    Case("CodeHost", "validate_delivery", ("", 0, None), (ifc.ARGUMENT_MISSING,),
         "a delivery is validated against something"),
)


# ---------------------------------------------------------------------------
# The stateful scenarios: the behaviour an implementation owes.
# ---------------------------------------------------------------------------

def _scenario_state_revision(impl):
    first = impl.submit(_request(request_id="REQ-A", register_revision=1))
    if not isinstance(first, ifc.StateAnswer) or not first.ok:
        raise ContractError(f"a request at the current revision was refused: "
                            f"{first!r}")
    try:
        impl.submit(_request(request_id="REQ-B", register_revision=0))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.STALE_REVISION:
            raise ContractError(f"an old revision refused as {exc.code}")
    else:
        raise ContractError("a request with an old register revision was accepted")


def _scenario_state_ids(impl):
    first = impl.submit(_request(request_id="REQ-9"))
    if not isinstance(first, ifc.StateAnswer) or first.request_id != "REQ-9":
        raise ContractError(f"submit returned {first!r} for REQ-9")
    try:
        impl.submit(_request(request_id="REQ-9"))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.REQUEST_ID_REUSED:
            raise ContractError(f"a reused request id refused as {exc.code}")
    else:
        raise ContractError("a reused request id was accepted")


def _scenario_lease_exclusive(impl):
    process = ifc.ProcessIdentity.current()
    first = impl.acquire("suite", "scope-1", "run-1", (process,), 60, None)
    if not isinstance(first, ifc.Lease) or first.state != "held":
        raise ContractError(f"acquire returned {first!r}, not a held Lease")
    try:
        impl.acquire("suite", "scope-1", "run-2", (), 60, None)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise ContractError(f"a second lease refused as {exc.code}")
    else:
        raise ContractError("a second lease on a held scope was granted")
    released = impl.release(first.lease_id, "run-1")
    if not isinstance(released, ifc.Lease):
        raise ContractError(f"release returned {released!r}, not a Lease")
    second = impl.acquire("suite", "scope-1", "run-2", (), 60, None)
    if not isinstance(second, ifc.Lease) or second.lease_id == first.lease_id:
        raise ContractError("a released lease did not free its scope")


def _scenario_lease_children(impl):
    first = impl.acquire("suite", "scope-2", "run-1",
                         (ifc.ProcessIdentity.current(),), 0, None)
    impl.release(first.lease_id, "run-1")
    expired = impl.acquire("suite", "scope-2", "run-1", (), 0, None)
    try:
        impl.reclaim(expired.lease_id, (ifc.ProcessIdentity.current(),))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_CHILD_ALIVE:
            raise ContractError(f"a live child refused as {exc.code}")
    else:
        raise ContractError("a lease with a live child was reclaimed")
    try:
        impl.reclaim(expired.lease_id, (ifc.ProcessIdentity(4, None),))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_CHILD_UNREADABLE:
            raise ContractError(f"an unreadable child refused as {exc.code}")
    else:
        raise ContractError("a lease with an unreadable child was reclaimed")
    impl.reclaim(expired.lease_id, ())


def _scenario_lease_time(impl):
    """An unexpired lease is not reclaimed and not released as overdue."""
    live = impl.acquire("worktree", "wt-30", "run-1", (), 3600, None)
    try:
        impl.reclaim(live.lease_id, ())
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_NOT_EXPIRED:
            raise ContractError(f"an unexpired reclaim refused as {exc.code}")
    else:
        raise ContractError("an unexpired lease was reclaimed")
    try:
        impl.release_overdue(live.lease_id, "lead", "cleanup", ())
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_NOT_EXPIRED:
            raise ContractError(f"a not-overdue release refused as {exc.code}")
    else:
        raise ContractError("a lease inside its time was released as overdue")


def _scenario_lease_processes(impl):
    lease = impl.acquire("suite", "scope-3", "run-1", (), 60, None)
    updated = impl.add_process(lease.lease_id, ifc.ProcessIdentity(4242, "1"),
                               "suite")
    if not isinstance(updated, ifc.Lease) or len(updated.processes) != 1:
        raise ContractError(f"add_process returned {updated!r}; the process is "
                            "not recorded")
    if impl.held("scope-3")[0].processes != updated.processes:
        raise ContractError("the held lease does not carry the added process")


def _scenario_remote_write_holder(impl):
    first = impl.acquire_remote_write("example/repo", "run-1", (), 60)
    if not isinstance(first, ifc.Lease) or first.kind != "remote_write":
        raise ContractError(f"acquire_remote_write returned {first!r}")
    try:
        impl.acquire_remote_write("Example/Repo", "run-2", (), 60)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise ContractError(f"a second holder refused as {exc.code}")
    else:
        raise ContractError("a second remote-write holder was granted")


def _scenario_slot(impl):
    first = impl.acquire_slot("s1/a", "sid-1", None, 60)
    if not isinstance(first, ifc.SlotLease):
        raise ContractError(f"acquire_slot returned {first!r}")
    try:
        impl.acquire_slot("s1/a", "sid-1", None, 60)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise ContractError(f"a second slot refused as {exc.code}")
    else:
        raise ContractError("a second slot for one session was granted")
    released = impl.release_slot(first.slot_id, "sid-1")
    if not isinstance(released, ifc.SlotLease):
        raise ContractError(f"release_slot returned {released!r}")
    if [slot.slot_id for slot in impl.held_slots()]:
        raise ContractError("a released slot is still held")


def _scenario_receipt_tree(impl):
    issued = impl.issue(_receipt())
    if not isinstance(issued, ifc.Receipt):
        raise ContractError(f"issue returned {issued!r}, not a Receipt")
    impl.validate(issued.receipt_id, issued.tree_hash)
    try:
        impl.validate(issued.receipt_id, "another-tree")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.RECEIPT_TREE_MISMATCH:
            raise ContractError(f"a differing tree refused as {exc.code}")
    else:
        raise ContractError("a differing-tree receipt was accepted")


def _scenario_receipt_evidence(impl):
    """Every evidence field is required; a store may not fill one in."""
    overrides = {"acceptance_item": "", "assignment_id": "", "provider_kind": "",
                 "provider_id": "", "origin": "", "input_hash": "",
                 "artifact_hash": "", "tree_hash": "", "observed_tree_hash": "",
                 "terminal_status": "", "verified_tree": "", "issued_by": "",
                 "issued_at": ""}
    for index, (field, empty) in enumerate(sorted(overrides.items())):
        receipt = _receipt(receipt_id=f"R-{index}")
        receipt = receipt.__class__(**{**receipt.__dict__, field: empty})
        try:
            impl.issue(receipt)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.RECEIPT_INCOMPLETE:
                raise ContractError(f"an empty {field} refused as {exc.code}")
        else:
            raise ContractError(f"a receipt with no {field} was stored")


def _scenario_receipt_exists(impl):
    """A receipt id is used once; one tree has one passed receipt (LED-3)."""
    first = impl.issue(_receipt(receipt_id="R-EX", ticket_key="PROJ-1",
                                acceptance_item="item-ex", tree_hash="tree-ex",
                                observed_tree_hash="tree-ex",
                                verified_tree="tree-ex"))
    if not isinstance(first, ifc.Receipt):
        raise ContractError(f"issue returned {first!r}")
    try:
        impl.issue(_receipt(receipt_id="R-EX", ticket_key="PROJ-1",
                            acceptance_item="item-other", tree_hash="tree-other",
                            observed_tree_hash="tree-other",
                            verified_tree="tree-other"))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.RECEIPT_EXISTS:
            raise ContractError(f"a reused receipt id refused as {exc.code}")
    else:
        raise ContractError("a receipt id was issued twice")
    try:
        impl.issue(_receipt(receipt_id="R-EX-2", ticket_key="PROJ-1",
                            acceptance_item="item-ex", tree_hash="tree-ex",
                            observed_tree_hash="tree-ex",
                            verified_tree="tree-ex"))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.RECEIPT_EXISTS:
            raise ContractError(f"a second passed receipt refused as {exc.code}")
    else:
        raise ContractError("one tree was passed twice")
    # the event id a receipt mints from its id can belong to another entity. A
    # store is written directly for it; the bench keeps the same id in its own
    # table, because it has no store to write (both refuse the same issue).
    connect = getattr(impl, "connection", None)
    if callable(connect):
        conn = connect()
        conn.execute("INSERT INTO events(id, seq, at, kind, entity_type, "
                     "entity_id, state_to, revision_before, revision_after) "
                     "VALUES(?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM events), "
                     "'t', 'state', 'ruling', 'R-CLASH', 'OPEN', 0, 1)",
                     (CLASH_EVENT,))
    try:
        impl.issue(_receipt(receipt_id="R-CLASH", acceptance_item="item-clash",
                            tree_hash="tree-clash",
                            observed_tree_hash="tree-clash",
                            verified_tree="tree-clash"))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a clash on the event id refused as {exc.code}")
    else:
        raise ContractError("an event id another entity holds was issued over")


def _scenario_state_case_twin(impl):
    """Two sids equal when case is folded are one spool directory."""
    first = impl.submit(_request(request_id="REQ-CASE", sid="Lane",
                                 register_revision=1))
    if not isinstance(first, ifc.StateAnswer):
        raise ContractError(f"submit returned {first!r}")
    try:
        impl.submit(_request(request_id="REQ-CASE-2", sid="lane",
                             register_revision=1))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.CASE_COLLISION:
            raise ContractError(f"a case-only sid refused as {exc.code}")
    else:
        raise ContractError("two sids differing only in case were both accepted")


def _scenario_grant_once(impl):
    impl.record_grant(_grant(grant_id="G-9", scope="merge-9"))
    live = impl.require_grant("merge-9")
    if not isinstance(live, ifc.Grant):
        raise ContractError(f"require_grant returned {live!r}")
    consumed = impl.consume_grant(live.grant_id, "action-1", "EV-1")
    if not isinstance(consumed, ifc.Grant) or not consumed.consumed_at:
        raise ContractError(f"consume_grant returned {consumed!r}")
    try:
        impl.consume_grant(live.grant_id, "action-2", "EV-2")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.GRANT_CONSUMED:
            raise ContractError(f"a second consume refused as {exc.code}")
    else:
        raise ContractError("a grant passed a second action")
    try:
        impl.require_grant("merge-9")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.GRANT_CONSUMED:
            raise ContractError(f"a consumed grant was handed out ({exc.code})")
    else:
        raise ContractError("a consumed grant still authorises an action")


def _scenario_grant_spent_source(impl):
    """One approval is one act, on the source as well as the grant."""
    spent = impl.record_grant(_grant(grant_id="G-SPENT", scope="spent-scope",
                                     source_id="github:comment:51"))
    if not isinstance(spent, ifc.Grant):
        raise ContractError(f"record_grant returned {spent!r}")
    impl.consume_grant(spent.grant_id, "the action", "EV-SPENT")
    try:
        impl.record_grant(_grant(grant_id="G-SPENT-2", scope="spent-scope",
                                 source_id="github:comment:51"))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.GRANT_CONSUMED:
            raise ContractError(f"a spent source refused as {exc.code}")
    else:
        raise ContractError("a consumed approval was recorded a second time")


def _scenario_register_duplicate(impl):
    """A ruling, relay or measurement id is recorded once."""
    duplicate = _ruling(ruling_id="RU-DUP", source_id="github:comment:41")
    impl.record_ruling(duplicate)
    try:
        # the same id is idempotent for the same words; other words are refused
        impl.record_ruling(_ruling(ruling_id="RU-DUP", text="other words",
                                   text_hash="h2",
                                   source_id="github:comment:41"))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a duplicate ruling refused as {exc.code}")
    else:
        raise ContractError("the same ruling was recorded twice")
    relay = ifc.Relay("RL-DUP", "sid", "name", 1, "r", "t", "h")
    impl.record_relay(relay)
    try:
        impl.record_relay(relay)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a duplicate relay refused as {exc.code}")
    else:
        raise ContractError("the same relay was recorded twice")
    measurement = _measurement(measurement_id="M-DUP", definitional_id="D-2")
    impl.record_measurement(measurement)
    try:
        impl.record_measurement(measurement)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a duplicate measurement refused as {exc.code}")
    else:
        raise ContractError("the same measurement was recorded twice")


def _scenario_grant_expired(impl):
    impl.record_grant(_grant(grant_id="G-8", scope="merge-8",
                             expires_at="2020-01-01T00:00:00"))
    try:
        impl.require_grant("merge-8", at="2026-12-21T00:00:00")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.GRANT_EXPIRED:
            raise ContractError(f"an expired grant refused as {exc.code}")
    else:
        raise ContractError("an expired grant authorised an action")


def _scenario_transcript_grant(impl):
    try:
        impl.record_grant(_grant(grant_id="G-7", scope="merge-7",
                                 source_kind="user_message",
                                 source_id="transcript"))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.TRANSCRIPT_NOT_APPROVAL:
            raise ContractError(f"a transcript grant refused as {exc.code}")
    else:
        raise ContractError("a grant sourced from a transcript was recorded")


def _scenario_hold_release(impl):
    """Every predicate type is only met by its own fact."""
    predicates = (
        ifc.HoldPredicate("ticket_status", ticket_key="PROJ-1",
                          ticket_state="DONE"),
        ifc.HoldPredicate("pr_merged", repo="example/repo", pr_number=1),
        ifc.HoldPredicate("at_green", at_id="AT-1"),
        ifc.HoldPredicate("ruling_present", ruling_id="RU-1"),
        ifc.HoldPredicate("time", due_at="2026-12-21T00:00:00"),
    )
    hold = impl.place_hold("s1", "a reason", "github:comment:1", predicates)
    if not isinstance(hold, ifc.Hold) or len(hold.predicates) != 5:
        raise ContractError(f"place_hold returned {hold!r}")
    if impl.evaluate_hold(hold.hold_id, {}).state != "held":
        raise ContractError("a hold with no facts counted as met")
    partial = {"ticket_status": {"PROJ-1": "DONE"},
               "pr_merged": {"example/repo": {1: True}},
               "at_green": {"AT-1": True},
               "ruling_present": {"RU-1": True}}
    if impl.evaluate_hold(hold.hold_id, partial).state != "held":
        raise ContractError("a time predicate counted as met before its time")
    full = dict(partial, now="2026-12-22T00:00:00")
    met = impl.evaluate_hold(hold.hold_id, full)
    if met.state != "released":
        raise ContractError(f"all predicates met did not release: {met!r}")


def _scenario_hold_release_reason(impl):
    impl.record_ruling(_ruling(ruling_id="RU-RELAY", author_kind="relay",
                               source_id="github:comment:21"))
    sources = {"github:comment:21": ifc.GRANT_RELAY_ACTIVE,
               "prompt:1": ifc.TRANSCRIPT_NOT_APPROVAL}
    for source, code in sources.items():
        try:
            impl.place_hold("s2-relayed", "a reason", source,
                            (ifc.HoldPredicate("at_green", at_id="AT-2"),))
        except ifc.InterfaceRefused as exc:
            if exc.code != code:
                raise ContractError(f"a hold from {source!r} refused as "
                                    f"{exc.code}, not {code}")
        else:
            raise ContractError(f"a hold from {source!r} was placed")
    hold = impl.place_hold("s2", "a reason", "github:comment:1",
                           (ifc.HoldPredicate("at_green", at_id="AT-2"),))
    for source, code in sources.items():
        try:
            impl.release_hold(hold.hold_id, "a reason", source)
        except ifc.InterfaceRefused as exc:
            if exc.code != code:
                raise ContractError(f"a release by {source!r} refused as "
                                    f"{exc.code}, not {code}")
        else:
            raise ContractError(f"a release by {source!r} was accepted")
    released = impl.release_hold(hold.hold_id, "the gate is green", "github:comment:9")
    if not isinstance(released, ifc.Hold):
        raise ContractError(f"release_hold returned {released!r}")
    if released.state != "released" or released.release_reason != "the gate is green":
        raise ContractError(f"a released hold does not record its reason: "
                            f"{released!r}")
    if [row.hold_id for row in impl.holds("s2")] != [hold.hold_id]:
        raise ContractError("holds did not list the released hold")


def _scenario_adjudication_open(impl):
    ruling = impl.record_definitional(
        ifc.DefinitionalRuling("D-9", "q", "the rule", candidates=("a", "b"),
                               condition_text="when X lands",
                               measurement_script="scripts/measure.py",
                               measurement_script_sha256="abc",
                               measurement_script_commit="0" * 40))
    if not isinstance(ruling, ifc.DefinitionalRuling):
        raise ContractError(f"record_definitional returned {ruling!r}")
    try:
        impl.decide_definitional("D-9", "a", "github:comment:1")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.ADJUDICATION_OPEN:
            raise ContractError(f"an unmet condition refused as {exc.code}")
    else:
        raise ContractError("an unmet condition was decided")
    met = impl.record_condition_met("D-9", "2026-12-22T00:00:00", "the PR merged")
    if not isinstance(met, ifc.DefinitionalRuling) or not met.condition_met_at:
        raise ContractError(f"record_condition_met returned {met!r}")


def _scenario_measurement_discriminates(impl):
    impl.record_definitional(
        ifc.DefinitionalRuling("D-8", "q", "the rule", candidates=("a", "b"),
                               measurement_script="scripts/measure.py",
                               measurement_script_sha256="abc",
                               measurement_script_commit="0" * 40))
    try:
        impl.record_measurement(_measurement(definitional_id="D-8",
                                             results={"a": 7, "b": 7},
                                             discriminating=True))
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.MEASUREMENT_NOT_DISCRIMINATING:
            raise ContractError(f"equal results refused as {exc.code}")
    else:
        raise ContractError("a measurement that gives one result for every "
                            "candidate was stored as discriminating")


def _scenario_plan_version(impl):
    """VERSION_CONFLICT is produced through the interface, not preloaded (B2).

    The version token is the adapter's own: the suite publishes over the version
    it read and never demands `"v1"`, so a platform with its own numbering is
    conformant.
    """
    key = seed_values(impl)["ticket_key"]
    try:
        token = impl.read_plan(key).version
    except ifc.InterfaceRefused:
        token = ""
    if token is None:
        raise ContractError("read_plan answered no version token")
    first = impl.publish_plan(key, _plan(locator="", digest="d1",
                                         version=token), token,
                              "bvh:suite-plan-v1")
    if not isinstance(first, ifc.Delivery):
        raise ContractError(f"publish_plan returned {first!r}")
    current = impl.read_plan(key)
    if current.digest != "d1":
        raise ContractError(f"the publish reads back digest {current.digest!r}; "
                            "the token is the adapter's, the digest is not")
    # the token is opaque: whatever it is now is what the next publish stands on
    if current.version is None:
        raise ContractError("read_plan answered no version token after a publish")
    try:
        impl.publish_plan(key, _plan(locator="", digest="d2",
                                     version=current.version), token,
                          "bvh:suite-plan-stale")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.VERSION_CONFLICT:
            raise ContractError(f"a stale expected version refused as {exc.code}")
    else:
        raise ContractError("a plan edit race was accepted")


def _scenario_ledger_cas(impl):
    """One revision rule, for every entity, computed by the ledger (F1, F2)."""
    conn = impl.connection()
    seed(conn)
    first = impl.append(conn, _event(event_id="EV-1", state_from="CODING",
                                     state_to="VERIFY"), 0)
    if not isinstance(first, ifc.Event):
        raise ContractError(f"append returned {first!r}")
    if (first.revision_before, first.revision_after) != (0, 1):
        raise ContractError(f"the first event carries "
                            f"{first.revision_before}/{first.revision_after}, "
                            "not 0/1; the ledger computes both")
    try:
        impl.append(conn, _event(event_id="EV-2"), 0)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.STALE_REVISION:
            raise ContractError(f"a stale revision refused as {exc.code}")
    else:
        raise ContractError("a stale expected revision was accepted")
    try:
        impl.append(conn, _event(event_id="EV-1"), 1)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a duplicate id refused as {exc.code}")
    else:
        raise ContractError("a duplicate event id was accepted")
    # an event that records no state still advances the revision
    third = impl.append(conn, _event(event_id="EV-3"), 1)
    if (third.revision_before, third.revision_after) != (1, 2):
        raise ContractError(f"a state-less event carries "
                            f"{third.revision_before}/{third.revision_after}, "
                            "not 1/2")
    impl.append(conn, _event(event_id="EV-4"), 2)
    # and every entity kind counts on its own, leases and grants included
    for kind in ("lease", "grant", "hold", "incident"):
        one = impl.append(conn, _event(
            event_id="EV-%s-1" % kind, kind="state", entity_type=kind,
            entity_id=kind + ":1", state_to=None), 0)
        if (one.revision_before, one.revision_after) != (0, 1):
            raise ContractError(f"a {kind} event carries "
                                f"{one.revision_before}/{one.revision_after}, "
                                "not 0/1")


def _check_settings_read(what, stated, declared=None):
    """A settings read: typed records, a closed state, one per name.

    `declared` is what the fixture says the platform states; a name it declares
    and the read does not carry is a failure (CFG-2's D5: the setting nobody
    read is the one that was absent), and so is a state other than the fixture's.
    """
    if not isinstance(stated, list) or not stated:
        raise ContractError(f"{what} stated no setting at all ({stated!r}); an "
                            "empty read is not 'all present'")
    names = []
    for one in stated:
        if not isinstance(one, ifc.SettingView):
            raise ContractError(f"{what} answered {one!r}, not a SettingView")
        if one.state not in ifc.SETTING_STATES:
            raise ContractError(f"{what} states {one.name!r} as {one.state!r}, "
                                f"not one of {list(ifc.SETTING_STATES)}")
        if one.name in names:
            raise ContractError(f"{what} states {one.name!r} twice")
        names.append(one.name)
    seen = {one.name: one.state for one in stated}
    for name, state in sorted((declared or {}).items()):
        if name not in seen:
            raise ContractError(f"{what} did not state {name!r}; a setting "
                                "nobody read is the setting that was absent")
        if seen[name] != state:
            raise ContractError(f"{what} states {name!r} as {seen[name]!r} where "
                                f"the fixture has it {state!r}")


MAX_PAGES = 20
# The page size the board scenario reads with; a fixture's gap of finished
# tickets must be longer than this, or filtering before paging cannot be shown.
BOARD_PAGE = 2
# A host's start time of a run: UTC, seconds precision, with Z.
_UTC_Z = re.compile(r"^(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
                     r"(?:\.\d+)?Z$")


def _read_board(impl, selection, page_size=3):
    """Read a selection page by page until an **empty** page; return its tickets.

    The query carries `page` (from 1) and `page_size`, the convention the frozen
    `list_ready` signature takes. The reader takes what each page gives and goes
    on until a page comes back empty: a **short** page is not the end, because a
    server may cap the size below what was asked, and ending there would drop the
    rest in silence.

    A repeated page, a page whose keys are all ones already read, a key twice on
    one page, or `MAX_PAGES` reached is `pagination_unverified`: a part of the
    board is never an order, and the read stops rather than answering with what
    it had.
    """
    seen = []
    keys_seen = set()
    previous = None
    for page in range(1, MAX_PAGES + 1):
        answer = impl.list_ready({"keys": list(selection), "page": page,
                                  "page_size": page_size})
        if not isinstance(answer, list):
            raise ContractError(f"list_ready page {page} returned {answer!r}, "
                                "not a list")
        if len(answer) > page_size:
            raise ContractError(
                f"page {page} carries {len(answer)} tickets where {page_size} "
                f"were asked for: a server that answers its own page size has "
                f"paged before it filtered, and a short page at the end of it is "
                f"not the end of the board (review2 A3 1b)")
        keys = [ticket.key for ticket in answer]
        if not keys:
            return seen
        if len(keys) != len(set(keys)):
            raise ContractError(f"page {page} carries {keys}, a key twice: "
                                "pagination_unverified")
        if previous is not None and keys == previous:
            raise ContractError(f"page {page} repeats page {page - 1} ({keys}): "
                                "pagination_unverified, and a repeated page is "
                                "not a board")
        if set(keys) <= keys_seen:
            raise ContractError(f"page {page} adds nothing new ({keys} were read "
                                "already): pagination_unverified")
        previous = keys
        keys_seen.update(keys)
        seen.extend(answer)
    raise ContractError(f"list_ready was still answering at page {MAX_PAGES}: "
                        "pagination_unverified, and a bounded read that cannot "
                        "end is not a board")


def _scenario_board(impl):
    """TRK-1: the board is offered whole — every page, nothing judged here.

    The adapter lists what the selection holds and is not finished, with each
    ticket's state and dependencies; ready, blocked and cyclic are
    `core/readiness.py`'s calls, so the adapter must neither drop a blocked
    ticket nor one in a cycle. The selection is read page by page until an empty
    page, and it mixes finished tickets between the open ones: a server that
    paged **before** filtering would hand back a finished ticket, and one that
    filtered after an empty page would come up in the middle of the read.
    """
    seeds = seed_values(impl)
    selection = list(seeds.get("board_keys") or ())
    open_keys = list(seeds.get("open_keys") or ())
    if not selection or not open_keys:
        raise SkipCall("the fixture declares no board (`board_keys` and "
                       "`open_keys` in contract_seed())")
    raw = seeds.get("raw_states") or {}
    for key, text in sorted(raw.items()):
        got = impl.read_ticket(key).state
        if got != text:
            raise ContractError(f"{key} reads back state {got!r} where the "
                                f"tracker states {text!r}: TicketView.state is "
                                f"the tracker's own text, unchanged")
    finished = [key for key in selection if key not in set(open_keys)]
    run = 0
    for key in selection:
        run = run + 1 if key in set(finished) else 0
        if run > BOARD_PAGE:
            break
    if run <= BOARD_PAGE:
        raise SkipCall("the fixture declares no run of finished tickets longer "
                       f"than the page size ({BOARD_PAGE}): a board filtered "
                       "before it is paged and one paged before it is filtered "
                       "would answer the same, so the rule would prove nothing")
    offered = _read_board(impl, selection, page_size=BOARD_PAGE)
    keys = [ticket.key for ticket in offered]
    missing = [key for key in open_keys if key not in set(keys)]
    if missing:
        raise ContractError(f"list_ready did not offer {missing}: every ticket "
                            f"of the selection that is not finished is on the "
                            f"board ({keys} were offered)")
    extra = [key for key in keys if key not in set(open_keys)]
    if extra:
        raise ContractError(f"list_ready offered {extra}, which are finished or "
                            "not in the selection")
    if len(keys) != len(set(keys)):
        raise ContractError(f"list_ready offered {keys}: a ticket twice")
    for ticket in offered:
        current = impl.read_ticket(ticket.key)
        if (ticket.state, tuple(ticket.dependencies)) != (
                current.state, tuple(current.dependencies)):
            raise ContractError(
                f"{ticket.key} came back as {ticket.state!r} with "
                f"{list(ticket.dependencies)} where the tracker holds "
                f"{current.state!r} with {list(current.dependencies)}: the board "
                "carries the state and the dependencies it read")


def _scenario_dependencies(impl):
    """TRK-1: dependencies point one way, and an unreadable link is not "free".

    The direction is the adapter's normalisation of the config's blocks link: the
    ticket that waits lists what it waits **for**, and the blocker lists nothing
    of it. A link the adapter cannot read makes the ticket unreadable — a ticket
    with no dependencies would read as ready.
    """
    seeds = seed_values(impl)
    pairs = list(seeds.get("blocked_pairs") or ())
    unreadable = seeds.get("unreadable_link_key")
    if not pairs or not unreadable:
        raise SkipCall("the fixture declares no dependency links "
                       "(`blocked_pairs`, `unreadable_link_key`)")
    for blocked, blocker in pairs:
        view = impl.read_ticket(blocked)
        if view.key != blocked:
            raise ContractError(f"read_ticket({blocked!r}) answered "
                                f"{view.key!r}: an answer for another key is not "
                                "an answer")
        if blocker not in view.dependencies:
            raise ContractError(f"{blocked} waits for {blocker} and its "
                                f"dependencies read {list(view.dependencies)}: "
                                "the link is normalised to the blockers")
        other = impl.read_ticket(blocker)
        if blocked in other.dependencies:
            raise ContractError(f"{blocker} lists {blocked} as a blocker, which "
                                "is the link the wrong way round")
    try:
        wrong = impl.read_ticket(unreadable)
    except ifc.InterfaceRefused:
        wrong = None
    if wrong is not None:
        raise ContractError(f"read_ticket answered {wrong!r} for a ticket whose "
                            "link cannot be read: an unreadable link makes the "
                            "ticket unreadable, and no dependencies reads as "
                            "ready")


def _scenario_cycle_offered(impl):
    """TRK-1: a cycle is offered as it is; refusals belong to readiness.

    Both members come back with the link that closes the cycle, because the
    adapter judges nothing. A board that hides them would leave the readiness
    check with nothing to refuse, and a cycle would read as a quiet board.
    """
    seeds = seed_values(impl)
    cycle = list(seeds.get("cycle_keys") or ())
    if len(cycle) < 2:
        raise SkipCall("the fixture declares no dependency cycle (`cycle_keys` "
                       "in contract_seed()), so the cycle rule would be proved "
                       "on a graph that has none")
    offered = [ticket.key for ticket in _read_board(impl, cycle)]
    missing = [key for key in cycle if key not in set(offered)]
    if missing:
        raise ContractError(f"list_ready did not offer {missing} of the cycle "
                            f"{cycle}: the adapter offers the board and judges "
                            "nothing, and a cycle is readiness's to refuse")
    for index, key in enumerate(cycle):
        view = impl.read_ticket(key)
        blocker = cycle[(index + 1) % len(cycle)]
        if blocker not in view.dependencies:
            raise ContractError(
                f"the fixture calls {cycle} a cycle, but {key} depends on "
                f"{list(view.dependencies)}, not on {blocker}")


def _check_done_statuses(stated):
    """CFG-2: every status of the done category carries its own owner-only rule.

    One name for the whole category hides a transition nobody restricted, so the
    tracker names the statuses (`done_statuses`, `present`, one per line) and
    `owner_only:<status>` for each. Every problem is collected and reported
    together: a consumer fixing one status should not have to run this again to
    learn the next.
    """
    by_name = {one.name: one for one in stated}
    done = by_name.get("done_statuses")
    if done is None:
        raise ContractError("the tracker states no `done_statuses`: the done "
                            "category is not named status by status, so no "
                            "status in it can be shown to be owner-only")
    if done.state != "present":
        raise ContractError(f"done_statuses is stated {done.state!r}, not "
                            "'present': a category that is not named cannot be "
                            "shown to be restricted")
    names = [line.strip() for line in str(done.value or "").splitlines()
             if line.strip()]
    if not names:
        raise ContractError("done_statuses is stated present with no status "
                            "names: an empty list is an ineffective rule and is "
                            "`absent`, and a done category with no status cannot "
                            "be restricted")
    problems = []
    for name in names:
        rule = by_name.get("owner_only:" + name)
        if rule is None:
            problems.append(f"done status {name!r} has no owner_only:{name}: a "
                            "transition in the done category nobody restricted")
        elif rule.state != "present":
            problems.append(f"owner_only:{name} is stated {rule.state!r}, not "
                            "'present': the done status is not shown to be "
                            "owner-only")
    if problems:
        raise ContractError("; ".join(problems))


def _scenario_tracker_settings(impl):
    """CFG-2: the tracker's conditions are read, with the state it states."""
    seeds = seed_values(impl)
    if "tracker_settings" not in seeds:
        raise SkipCall("the fixture declares no `tracker_settings`: the states "
                       "it expects would go unchecked")
    stated = impl.read_settings()
    _check_settings_read("the tracker", stated, seeds["tracker_settings"])
    _check_done_statuses(stated)


def _scenario_missing_plan(impl):
    """PLN-2: a home read that holds no plan is an answer, and a first publish.

    The empty answer is what lets a planner lane draft; a refusal there would
    make "no plan" and "cannot read" the same thing, and drafting over a plan
    that exists but could not be read is the fault PLN-2 forbids.
    """
    seeds = seed_values(impl)
    key = seeds.get("planless_key")
    if not key:
        raise SkipCall("the fixture declares no ticket without a plan "
                       "(`planless_key` in contract_seed())")
    try:
        empty = impl.read_plan(key)
    except ifc.InterfaceRefused as exc:
        raise ContractError(f"read_plan refused {exc.code} for a ticket the "
                            "fixture has no plan for: a home that holds no plan "
                            "is an answer, and a refusal means 'not known' (no "
                            "draft, no dispatch)") from None
    if not isinstance(empty, ifc.PlanView):
        raise ContractError(f"read_plan answered {empty!r}, not a PlanView")
    if empty.locator or empty.digest or empty.body is not None:
        raise ContractError(f"read_plan answered {empty!r} for a ticket the "
                            "fixture has no plan for: an empty locator and "
                            "digest are what an empty home says")
    first = impl.publish_plan(key, _plan(locator="", version="v1"),
                              empty.version, "bvh:suite-first-plan")
    if not isinstance(first, ifc.Delivery):
        raise ContractError(f"the first publish returned {first!r}")
    current = impl.read_plan(key)
    if not current.locator or not current.digest:
        raise ContractError(f"after a first publish read_plan still holds no "
                            f"plan: {current!r}: the tracker gives the plan its "
                            "own locator")
    if current.digest != _plan(locator="", version="v1").digest:
        raise ContractError(f"the published plan reads back digest "
                            f"{current.digest!r}, not the digest it was sent")
    second = impl.publish_plan(key, _plan(locator="", digest="d2", version="v2"),
                               current.version, "bvh:suite-second-plan")
    if not isinstance(second, ifc.Delivery):
        raise ContractError(f"the second publish returned {second!r}")
    again = impl.read_plan(key)
    if not again.locator:
        raise ContractError("a second publish emptied the plan's locator: the "
                            "home reads as empty, and a planner lane would draft "
                            "over a plan that exists")
    if again.digest != "d2":
        raise ContractError(f"the second publish reads back digest "
                            f"{again.digest!r}, not the digest it was sent: a "
                            "publish that keeps the old text is not a publish")
    try:
        impl.publish_plan(key, _plan(locator="", digest="d3", version="v3"),
                          empty.version, "bvh:suite-stale-plan")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.VERSION_CONFLICT:
            raise ContractError(f"a publish at the first publish's version "
                                f"refused as {exc.code}")
    else:
        raise ContractError("the version a first publish used still publishes")
    unchanged = impl.read_plan(key)
    if (unchanged.digest, unchanged.version) != (again.digest, again.version):
        raise ContractError(f"a refused publish changed the plan: {again!r} then "
                            f"{unchanged!r}")


def _scenario_host_settings(impl):
    """CFG-2: a ref's restrictions, and a pattern's weakest, as the host states them.

    A ref is read as the host states it; a **pattern** with one trailing `*` is
    read as the weakest per setting over the refs that match and a ref that would
    be created under it, so a rule that holds on one branch is no rule for the
    branches to come. A rule with no effect (a count setting stated `present` with
    `0`) is `absent`, never `present`.
    """
    seeds = seed_values(impl)
    if "host_settings" not in seeds:
        raise SkipCall("the fixture declares no `host_settings`")
    declared = seeds["host_settings"]
    counts = tuple(seeds.get("count_settings") or ("required_approvals",))
    for ref in sorted(declared):
        stated = impl.read_settings(ref)
        for one in stated:
            if one.name in counts and one.state == "present" \
                    and str(one.value or "").strip() in ("0", "[]", ""):
                raise ContractError(f"{ref!r} states {one.name}={one.value!r} "
                                    "as present: a rule with no effect is "
                                    "`absent`, not `present`")
        _check_settings_read(f"the host for {ref!r}", stated, declared[ref])
    for pattern, expected in sorted((seeds.get("host_patterns") or {}).items()):
        _check_settings_read(f"the host for the pattern {pattern!r}",
                             impl.read_settings(pattern), expected)


def _scenario_assignment_replay(impl):
    """PLN-4: a field write holds what it wrote, over the version it read.

    Four faults are refused here, each named: a delivery that does not read back
    the value written, a field the adapter will not write answered as delivered,
    a stale version that writes anyway, and one intent key spent on another
    ticket. A field write also leaves its key in a note comment, and the object
    the lookup answers carries the hash of the field's **current value**.
    """
    seeds = seed_values(impl)
    key = seeds["ticket_key"]
    for name in ("second_ticket_key", "field_name", "unwritable_field"):
        if not seeds.get(name):
            raise SkipCall(f"the fixture declares no `{name}`, so the check it "
                           "carries would vanish in silence")
    other = seeds["second_ticket_key"]
    field = seeds["field_name"]
    before = impl.read_field(key, field)
    if not isinstance(before, ifc.FieldView):
        raise ContractError(f"read_field returned {before!r}")
    value = "arguspilot.assignment/v1:nonce-1"
    first = impl.set_field(key, field, value, before.version, "bvh:suite-assign-1")
    if not isinstance(first, ifc.Delivery):
        raise ContractError(f"set_field returned {first!r}")
    if first.read_back != value:
        raise ContractError(f"set_field read back {first.read_back!r} where it "
                            f"wrote {value!r}: the delivery must carry the "
                            "value, and only the value")
    after = impl.read_field(key, field)
    if after.value != value:
        raise ContractError(f"the field holds {after.value!r} after {value!r} was "
                            "written: the field holds the value exactly")
    found = _found(impl, "bvh:suite-assign-1")
    if not isinstance(found, ifc.Found) or found.kind != "field":
        raise ContractError(f"the field write is not found as kind 'field': "
                            f"{found!r}")
    if found.body_hash != _value_hash(after.value):
        raise ContractError("Found.body_hash is not the hash of the field's "
                            f"current value ({found.body_hash!r}): a note line "
                            "must never be hashed with it")
    notes = _listed(impl, key, "bvh:suite-assign-1")
    if not notes:
        raise ContractError("no note comment carries the field write's key: the "
                            "key lives in a note written after the field")
    again = impl.set_field(key, field, value, after.version, "bvh:suite-assign-1")
    if again.read_back != value:
        raise ContractError(f"the same key and arguments read back "
                            f"{again.read_back!r}: one write answered one value")
    if len(_listed(impl, key, "bvh:suite-assign-1")) != 1:
        raise ContractError("a replay of one intent key left a second note: one "
                            "key writes one note")
    impl.comment(key, "a body", "bvh:suite-one-comment")
    impl.comment(key, "a body", "bvh:suite-one-comment")
    if len(_listed(impl, key, "bvh:suite-one-comment")) != 1:
        raise ContractError("one intent key made two comments: a write is "
                            "idempotent on its key")
    try:
        impl.set_field(key, field, "arguspilot.assignment/v1:nonce-2",
                       after.version, "bvh:suite-assign-1")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a spent key refused as {exc.code}")
    else:
        raise ContractError("one intent key wrote a second value")
    if impl.read_field(key, field).value != value:
        raise ContractError("a refused write changed the field")
    try:
        impl.set_field(key, field, "arguspilot.assignment/v1:nonce-3",
                       before.version, "bvh:suite-assign-stale")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.VERSION_CONFLICT:
            raise ContractError(f"a stale version refused as {exc.code}")
    else:
        raise ContractError("a write over a stale version landed")
    if impl.read_field(key, field).value != value:
        raise ContractError("a stale write changed the field: nothing is "
                            "written when the version is not the one read")
    notes = _listed(impl, key, "bvh:suite-assign-stale")
    if notes:
        raise ContractError("a refused write left its note behind: the note is "
                            "written after the field, and a write that wrote "
                            "nothing writes no note")
    try:
        impl.set_field(other, field, value, impl.read_field(other, field).version,
                       "bvh:suite-assign-1")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a key spent on another ticket refused as "
                                f"{exc.code}")
    else:
        raise ContractError("one intent key wrote the same value to another "
                            "ticket")
    try:
        impl.read_field("PROJ-404", field)
    except ifc.InterfaceRefused as exc:
        if exc.code not in (ifc.ADAPTER_UNKNOWN, ifc.ADAPTER_REFUSED):
            raise ContractError(f"an unknown ticket's field refused as {exc.code}")
    else:
        raise ContractError("an unknown ticket answered a field value: 'not "
                            "known' is never an empty value")
    unwritable = seeds["unwritable_field"]
    try:
        impl.set_field(key, unwritable, "3", "0", "bvh:suite-unwritable")
    except ifc.InterfaceRefused as exc:
        if exc.code not in (ifc.ADAPTER_REFUSED, ifc.ADAPTER_UNKNOWN):
            raise ContractError(f"a field the adapter will not write refused as "
                                f"{exc.code}")
        if unwritable not in str(exc.detail or ""):
            raise ContractError(f"the refusal does not name {unwritable!r}")
    else:
        raise ContractError(f"a field the adapter will not write was answered "
                            f"as delivered ({unwritable!r})")
    try:
        impl.read_field(key, unwritable)
    except ifc.InterfaceRefused as exc:
        if exc.code not in (ifc.ADAPTER_REFUSED, ifc.ADAPTER_UNKNOWN):
            raise ContractError(f"a field the adapter will not read refused as "
                                f"{exc.code}")
    else:
        raise ContractError("a field the adapter will not read answered a value")


class _RefusalProbe:  # pragma: no cover - the suite only names its shape
    """A field the adapter will not write is refused, and the scenario proves it
    through `seed_values(impl)["unwritable_field"]` when the fixture declares
    one; the fake's own test holds it."""


def _value_hash(value):
    """The hash a field write's `Found.body_hash` carries: the value, alone."""
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _utc_time(text):
    """A host's start time, parsed: real UTC with `Z`, fractions allowed (MRG-1).

    A regex lets `2026-99-99T99:99:99Z` through; the value has to be a date and a
    time that exist, so the seconds (and an optional fraction) are parsed and the
    date is built, and anything that will not build is not a time.
    """
    from datetime import datetime
    match = _UTC_Z.match(str(text or ""))
    if not match:
        return None
    try:
        return datetime.strptime(match.group("stamp"), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _moves(current, state):
    """Is `current` -> `state` a legal move in the ticket table (or no move)?

    A platform's status text is its own (`In Progress`), so a double that stores
    the raw text still judges a transition on the vocabulary word it means.
    """
    return (state == current
            or state in schema.TICKET_TRANSITIONS.get(current, ()))


def _utc_z(text):
    """A host's start time, as the interface carries it (MRG-1)."""
    return _utc_time(text) is not None

def _scenario_run_times(impl):
    """MRG-1: a run states its own start time, and two runs keep their order.

    `started_at` is the host's word in UTC with `Z`; `None` is the honest "the
    host does not say", and anything else — a local time, a time without `Z` —
    is not a time this interface carries. Two runs of one commit come back in
    the host's order, so a consumer never reads the older as the newer.
    """
    seeds = seed_values(impl)
    first = impl.read_run(seeds["run_id"])
    if not isinstance(first, ifc.RunView):
        raise ContractError(f"read_run returned {first!r}")
    if first.started_at is not None and not _utc_z(first.started_at):
        raise ContractError(f"read_run states started_at {first.started_at!r}: "
                            "a time the host states is UTC with Z, and None is "
                            "'the host does not say'")
    ids = list(seeds.get("run_ids") or ())
    if len(ids) < 2:
        raise SkipCall("the fixture declares fewer than two runs of one commit "
                       "(`run_ids` in contract_seed())")
    commit = seeds.get("run_commit") or seeds.get("base_sha") or seeds.get("base_ref")
    listed = impl.runs_for_commit(seeds["repo"], commit)
    if not isinstance(listed, list):
        raise ContractError(f"runs_for_commit returned {listed!r}, not a list")
    order = [run.run_id for run in listed if run.run_id in set(ids)]
    if sorted(order) != sorted(ids):
        raise ContractError(f"runs_for_commit answered {order} where the fixture "
                            f"holds {ids} on one commit: every run of the commit "
                            "is there, in the host's own order")
    stated = [run.started_at for run in listed if run.run_id in set(ids)]
    for when in stated:
        if when is not None and not _utc_z(when):
            raise ContractError(f"a run states started_at {when!r}: UTC with Z, "
                                "seconds and optional fractions, or None when "
                                "the host does not say")
    for run_id in ids:
        single = impl.read_run(run_id)
        listed_one = [run for run in listed if run.run_id == run_id][0]
        if single.started_at != listed_one.started_at:
            raise ContractError(f"{run_id} states {single.started_at!r} by id and "
                                f"{listed_one.started_at!r} in its commit's list: "
                                "one run has one start time")


def _scenario_lookup_and_prs(impl):
    base = seed_values(impl)["base_ref"]
    rev = _head_rev(impl)
    impl.create_branch("topic-9", rev, "bvh:91")
    number = impl.open_pr("topic-9", base, "t", "bvh:90", "bvh:90")
    found = _found(impl, "bvh:90")
    if not isinstance(found, ifc.Found):
        raise ContractError(f"lookup_by_key returned {found!r}")
    listed = impl.list_prs(base)
    if not isinstance(listed, list) or not listed:
        raise ContractError(f"list_prs returned {listed!r}")
    if not isinstance(impl.read_pr_comments(number), list):
        raise ContractError("read_pr_comments did not return a list")


def _scenario_branch_and_merge(impl):
    base = seed_values(impl)["base_ref"]
    rev = _head_rev(impl)               # a second commit, not the base's head
    written = impl.create_branch("topic-1", rev, "bvh:1")
    if not isinstance(written, ifc.RefWrite):
        raise ContractError(f"create_branch returned {written!r}")
    try:
        impl.create_branch("topic-1", rev, "bvh:2")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.BRANCH_EXISTS:
            raise ContractError(f"an existing branch refused as {exc.code}")
    else:
        raise ContractError("an existing branch was created again")
    number = impl.open_pr("topic-1", base, "t", "b", "bvh:3")
    if not isinstance(number, int):
        raise ContractError(f"open_pr returned {number!r}")
    state = impl.pr_state(number)
    if not isinstance(state, ifc.PrView):
        raise ContractError(f"pr_state returned {state!r}")
    merged = impl.merge(number, state.head_sha, state.base_sha, "m", "bvh:4")
    if not isinstance(merged, str) or not merged:
        raise ContractError(f"merge returned {merged!r}, not a merge commit")
    try:
        impl.approve(number, "another-head", "bvh:5")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.HEAD_MOVED:
            raise ContractError(f"an approval on another head refused as "
                                f"{exc.code}")
    else:
        raise ContractError("an approval landed on a head the caller did not name")


def _scenario_definitional_closes(impl):
    """F5: a register whose decide_definitional never succeeds cannot pass."""
    closed = impl.decide_definitional("D-1", "a", "github:comment:1")
    if not isinstance(closed, ifc.DefinitionalRuling):
        raise ContractError(f"decide_definitional returned {closed!r}")
    if closed.condition_state != "CLOSED":
        raise ContractError(f"a decided ruling is {closed.condition_state!r}, "
                            "not CLOSED")
    if closed.chosen_candidate != "a":
        raise ContractError(f"the decided candidate is "
                            f"{closed.chosen_candidate!r}, not 'a'")
    # a closed ruling is final: its id and its measurements are refused
    for label, call in (
            ("the same id again", lambda: impl.record_definitional(
                ifc.DefinitionalRuling("D-1", "q", "other words",
                                       candidates=("a", "b"),
                                       measurement_script="scripts/measure.py",
                                       measurement_script_sha256="abc",
                                       measurement_script_commit="0" * 40))),
            ("a second measurement", lambda: impl.record_measurement(
                _measurement(measurement_id="M-CLOSED", definitional_id="D-1",
                             attempt_no=2)))):
        try:
            call()
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.ADJUDICATION_OPEN:
                raise ContractError(f"{label} of a closed ruling refused as "
                                    f"{exc.code}")
        else:
            raise ContractError(f"{label} of a closed ruling was accepted")


def _take_event(impl, event_id):
    """Give a store an event id another writer already used.

    A store gets a real row; the bench keeps the ids in `taken_event_ids`,
    because it has no store to write. Neither is a silent skip: an
    implementation with neither a connection nor that set fails the scenario.
    """
    connect = getattr(impl, "connection", None)
    if callable(connect):
        conn = connect()
        if not conn.execute("SELECT 1 FROM events WHERE id=?",
                            (event_id,)).fetchone():
            conn.execute(
                "INSERT INTO events(id, seq, at, kind, entity_type, entity_id, "
                "state_to, revision_before, revision_after) VALUES(?, "
                "(SELECT COALESCE(MAX(seq), 0) + 1 FROM events), 't', 'state', "
                "'taken', ?, 'OPEN', 0, 1)", (event_id, event_id))
        return event_id
    taken = getattr(impl, "taken_event_ids", None)
    if taken is None:
        raise ContractError("the implementation has no store and no set of "
                            "taken event ids; the scenario cannot stage the clash")
    taken.add(event_id)
    return event_id


def derived_event_id(impl, entity_type, entity_id, kind):
    """The id a call derives next for one entity: `<type>:<id>:<kind>:<rev+1>`.

    A store is asked for the entity's current revision; a bench without one has
    appended nothing, so its first event is revision 1.
    """
    connect = getattr(impl, "connection", None)
    revision = 0
    if callable(connect):
        row = connect().execute(
            "SELECT COALESCE(MAX(revision_after), 0) FROM events "
            "WHERE entity_type=? AND entity_id=?",
            (entity_type, entity_id)).fetchone()
        revision = int(row[0]) if row and row[0] is not None else 0
    return "%s:%s:%s:%d" % (entity_type, entity_id, kind, revision + 1)


def _scenario_derived_event_id(impl):
    """An event id derived from a row is appended once (LED-1)."""
    predicate = (ifc.HoldPredicate("at_green", at_id="AT-5"),)
    hold = impl.place_hold("clash-scope", "a reason", "github:comment:61",
                           predicate)
    taken = _take_event(impl, derived_event_id(impl, "hold",
                                                hold.hold_id, "released"))
    try:
        impl.evaluate_hold(hold.hold_id, {"at_green": {"AT-5": True}})
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a taken event id refused as {exc.code}")
    else:
        raise ContractError("evaluate_hold appended an event id already used")
    second = impl.place_hold("clash-scope-2", "a reason", "github:comment:62",
                             predicate)
    _take_event(impl, derived_event_id(impl, "hold", second.hold_id,
                                       "released"))
    try:
        impl.release_hold(second.hold_id, "a reason", "github:comment:62")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a taken release id refused as {exc.code}")
    else:
        raise ContractError("release_hold appended an event id already used")
    _take_event(impl, derived_event_id(impl, "definitional", "D-2",
                                       "condition"))
    try:
        impl.record_condition_met("D-2", "2026-12-22T00:00:00", "it landed")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a taken condition id refused as {exc.code}")
    else:
        raise ContractError("record_condition_met appended an event id already "
                            "used")
    impl.record_grant(_grant(grant_id="G-CLASH", scope="clash-grant"))
    try:
        impl.consume_grant("G-CLASH", "an action", taken)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a taken action id refused as {exc.code}")
    else:
        raise ContractError("consume_grant appended an event id already used")


def _scenario_release_overdue(impl):
    """F5: the lead's release of an overdue lease returns the released lease."""
    lease = impl.acquire("suite", "overdue-scope", "run-1", (), 0, None)
    released = impl.release_overdue(lease.lease_id, "lead-1", "past its end",
                                    ())
    if not isinstance(released, ifc.Lease):
        raise ContractError(f"release_overdue returned {released!r}")
    if released.state != "released" or released.release_owner_id != "lead-1":
        raise ContractError(f"release_overdue returned {released!r}, not a "
                            "release by the lead")
    try:
        impl.release_overdue(lease.lease_id, "lead-1", "again", ())
    except ifc.InterfaceRefused as exc:
        if exc.code not in (ifc.LEASE_NOT_HELD, ifc.LEASE_NOT_EXPIRED):
            raise ContractError(f"a second release refused as {exc.code}")
    else:
        raise ContractError("an already released lease was released twice")


def _scenario_merge_is_pinned(impl):
    """F5: a merge that ignores a moved head or base would pass everything else."""
    base = seed_values(impl)["base_ref"]
    rev = _head_rev(impl)
    impl.create_branch("pinned", rev, "bvh:p1")
    number = impl.open_pr("pinned", base, "t", "b", "bvh:p2")
    state = impl.pr_state(number)
    try:
        impl.merge(number, "another-head", state.base_sha, "m", "bvh:p3")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.HEAD_MOVED:
            raise ContractError(f"a merge on another head refused as {exc.code}")
    else:
        raise ContractError("a merge landed on a head the caller did not name")
    try:
        impl.merge(number, state.head_sha, "another-base", "m", "bvh:p4")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.BASE_MOVED:
            raise ContractError(f"a merge on another base refused as {exc.code}")
    else:
        raise ContractError("a merge landed on a base the caller did not name")
    merged = impl.merge(number, state.head_sha, state.base_sha, "m", "bvh:p5")
    if not isinstance(merged, str) or not merged:
        raise ContractError(f"merge returned {merged!r}")


# One sentence of an adapter's text, one number, one scenario (review2 S1). The
# text carries the number; this table says which scenario runs it, and
# `core/tests/test_contract_suite.py` compares the two lists both ways. Each
# number's wrong adapter is listed in docs/steps/S-PLN-A.md.
# Every seed a scenario of an interface reads (review2 A2): a missing or empty
# one fails the run and names the seed, instead of letting the check it carries
# vanish. `check_scenarios` enforces it before each scenario.
SEED_REQUIRED = {
    "TrackerAdapter": ("ticket_key", "planless_key", "board_keys", "open_keys",
                       "cycle_keys", "blocked_pairs", "unreadable_link_key",
                       "tracker_settings", "field_name", "unwritable_field",
                       "second_ticket_key", "raw_states"),
    "CodeHost": ("base_ref", "repo", "host_settings", "host_patterns",
                 "count_settings", "run_ids", "run_commit"),
}

SENTENCES = {
    "T1": "every page of the board is offered, nothing judged",
    "T2": "every page of the board is offered, nothing judged",
    "T3": "every page of the board is offered, nothing judged",
    "T4": "dependencies point one way, and an unreadable link is not free",
    "T5": "a replayed field write is refused",
    "T6": "a replayed field write is refused",
    "T7": "the tracker conditions are read with their state",
    "T8": "the branch restrictions are read with their state",
    "T9": "a run states its time, and two runs keep their order",
}

SCENARIOS: Tuple[Scenario, ...] = (
    Scenario("StateService", "a request needs its ticket's revision",
             _scenario_state_revision, (ifc.STALE_REVISION,)),
    Scenario("StateService", "a request id is used once", _scenario_state_ids,
             (ifc.REQUEST_ID_REUSED,)),
    Scenario("StateService", "two sids differing only in case are one",
             _scenario_state_case_twin, (ifc.CASE_COLLISION,)),
    Scenario("LeaseStore", "one holder, and a release that frees",
             _scenario_lease_exclusive, (ifc.LEASE_HELD,)),
    Scenario("LeaseStore", "a child alive or unreadable holds the lease",
             _scenario_lease_children,
             (ifc.LEASE_CHILD_ALIVE, ifc.LEASE_CHILD_UNREADABLE)),
    Scenario("LeaseStore", "an unexpired lease is not reclaimed",
             _scenario_lease_time, (ifc.LEASE_NOT_EXPIRED,)),
    Scenario("LeaseStore", "a process added is on the lease",
             _scenario_lease_processes, ()),
    Scenario("LeaseStore", "one remote-write holder per repo",
             _scenario_remote_write_holder, (ifc.LEASE_HELD,)),
    Scenario("LeaseStore", "one slot per session, and a release frees it",
             _scenario_slot, (ifc.LEASE_HELD,)),
    Scenario("ReceiptStore", "a differing tree is rejected", _scenario_receipt_tree,
             (ifc.RECEIPT_TREE_MISMATCH,)),
    Scenario("ReceiptStore", "every evidence field is required",
             _scenario_receipt_evidence, (ifc.RECEIPT_INCOMPLETE,)),
    Scenario("ReceiptStore", "a receipt id and a passed tree are used once",
             _scenario_receipt_exists,
             (ifc.RECEIPT_EXISTS, ifc.DUPLICATE_EVENT)),
    Scenario("AuthorityRegister", "a grant passes one action", _scenario_grant_once,
             (ifc.GRANT_CONSUMED,)),
    Scenario("AuthorityRegister", "a spent approval is not recorded again",
             _scenario_grant_spent_source, (ifc.GRANT_CONSUMED,)),
    Scenario("AuthorityRegister", "a ruling, relay or measurement is recorded once",
             _scenario_register_duplicate, (ifc.DUPLICATE_EVENT,)),
    Scenario("AuthorityRegister", "an expired grant authorises nothing",
             _scenario_grant_expired, (ifc.GRANT_EXPIRED,)),
    Scenario("AuthorityRegister", "a transcript is not an approval",
             _scenario_transcript_grant, (ifc.TRANSCRIPT_NOT_APPROVAL,)),
    Scenario("AuthorityRegister", "a hold releases only on its predicates",
             _scenario_hold_release, ()),
    Scenario("AuthorityRegister", "a hold released by hand records why",
             _scenario_hold_release_reason,
             (ifc.GRANT_RELAY_ACTIVE, ifc.TRANSCRIPT_NOT_APPROVAL)),
    Scenario("AuthorityRegister", "a conditional adjudication stays open",
             _scenario_adjudication_open, (ifc.ADJUDICATION_OPEN,)),
    Scenario("AuthorityRegister", "a measurement must discriminate",
             _scenario_measurement_discriminates,
             (ifc.MEASUREMENT_NOT_DISCRIMINATING,)),
    Scenario("Ledger", "one event per revision, one per id", _scenario_ledger_cas,
             (ifc.STALE_REVISION, ifc.DUPLICATE_EVENT)),
    Scenario("CodeHost", "a branch is created once, a merge is pinned",
             _scenario_branch_and_merge,
             (ifc.BRANCH_EXISTS, ifc.BASE_MOVED, ifc.HEAD_MOVED)),
    Scenario("CodeHost", "a write is found by its key, and PRs are listed",
             _scenario_lookup_and_prs, ()),
    Scenario("CodeHost", "a merge is pinned to its head and its base",
             _scenario_merge_is_pinned,
             (ifc.BASE_MOVED, ifc.HEAD_MOVED)),
    Scenario("LeaseStore", "the lead releases an overdue lease",
             _scenario_release_overdue,
             (ifc.LEASE_NOT_EXPIRED, ifc.LEASE_NOT_HELD)),
    Scenario("TrackerAdapter", "a plan edit race loses nothing",
             _scenario_plan_version, (ifc.VERSION_CONFLICT,)),
    Scenario("TrackerAdapter", "every page of the board is offered, nothing judged",
             _scenario_board, ()),
    Scenario("TrackerAdapter", "a cycle is offered as it is, not hidden",
             _scenario_cycle_offered, ()),
    Scenario("TrackerAdapter", "dependencies point one way, and an unreadable "
                               "link is not free", _scenario_dependencies, ()),
    Scenario("TrackerAdapter", "the tracker conditions are read with their state",
             _scenario_tracker_settings, ()),
    Scenario("TrackerAdapter", "a planless home is answered, and a first publish "
                               "uses its version",
             _scenario_missing_plan, (ifc.VERSION_CONFLICT,)),
    Scenario("TrackerAdapter", "a replayed field write is refused",
             _scenario_assignment_replay, (ifc.DUPLICATE_EVENT,)),
    Scenario("CodeHost", "the branch restrictions are read with their state",
             _scenario_host_settings, ()),
    Scenario("CodeHost", "a run states its time, and two runs keep their order",
             _scenario_run_times, ()),
    Scenario("AuthorityRegister", "a met condition lets the ruling close",
             _scenario_definitional_closes,
             (ifc.ADJUDICATION_OPEN, ifc.MEASUREMENT_UNREGISTERED)),
    Scenario("AuthorityRegister", "an event id derived from a row is used once",
             _scenario_derived_event_id, (ifc.DUPLICATE_EVENT,)),
)

# Each prepare is a named function, not a closure: its body — the literals it
# uses included — is inside the freeze (item 3), so a changed argument to a
# success case is a change like any other.
def _call_lease_add_process(impl):
    lease = impl.acquire("worktree", "wt-2", "run-1", (), 60, None)
    return (lease.lease_id, ifc.ProcessIdentity(1, "1"))


def _call_lease_release(impl):
    lease = impl.acquire("worktree", "wt-3", "run-1", (), 60, None)
    return (lease.lease_id, "run-1", "done")


def _call_lease_release_overdue(impl):
    lease = impl.acquire("worktree", "wt-4", "run-1", (), 0, None)
    return (lease.lease_id, "lead-1", "past its end", ())


def _call_overdue(impl):
    return (None, 0)


def _call_lease_reclaim(impl):
    lease = impl.acquire("worktree", "wt-5", "run-1", (), 0, None)
    return (lease.lease_id, ())


def _call_release_slot(impl):
    slot = impl.acquire_slot("s1/c", "sid-2", None, 60)
    return (slot.slot_id, "sid-2")


def _call_require_grant(impl):
    impl.record_grant(_grant(grant_id="G-Q", scope="req-scope"))
    return ("req-scope",)


def _call_consume_grant(impl):
    impl.record_grant(_grant(grant_id="G-U", scope="use-scope"))
    return ("G-U", "action-1", "EV-1")


def _call_evaluate_hold(impl):
    hold = impl.place_hold(
        "eval-scope", "why", "github:comment:1",
        (ifc.HoldPredicate("ticket_status", ticket_key=SEED_TICKET,
                           ticket_state="DONE"),))
    return (hold.hold_id, {"ticket_status": {SEED_TICKET: "DONE"}})


def _call_release_hold(impl):
    hold = impl.place_hold(
        "release-scope", "why", "github:comment:1",
        (ifc.HoldPredicate("ticket_status", ticket_key=SEED_TICKET,
                           ticket_state="DONE"),))
    return (hold.hold_id, "the reason", "github:comment:1")


def _call_receipt_read(impl):
    impl.issue(_receipt(receipt_id="R-R", tree_hash="tree-r",
                        observed_tree_hash="tree-r", verified_tree="tree-r"))
    return ("R-R",)


def _call_receipt_validate(impl):
    impl.issue(_receipt(receipt_id="R-V", tree_hash="tree-v",
                        observed_tree_hash="tree-v", verified_tree="tree-v"))
    return ("R-V", "tree-v")


def _host_branch(impl, suffix):
    """A branch at the base head and moved **forward** to the seeded commit.

    A real host refuses a branch move that is not a fast-forward, and refuses a
    pull request with no commit of its own, so the suite creates the branch at
    the base's head and then moves it to the seed's second commit (which must
    descend from the base head). A host that declares no second commit gets the
    base head back and must accept a PR whose head is its base — behaviour a real
    host does not have.
    """
    seed = seed_values(impl)
    base = seed["base_ref"]
    base_sha = impl.read_head(base)
    head = seed.get("head_sha")
    name = "bvh/suite-" + suffix
    try:
        impl.create_branch(name, base_sha, "bvh:suite-branch-" + suffix)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.BRANCH_EXISTS:
            raise
    if head and head != base_sha:
        impl.tree_of(head)          # the commit must exist
        impl.update_branch(name, head, base_sha, "bvh:suite-move-" + suffix)
        return name, head, base, head
    return name, base_sha, base, base_sha


def _host_pair(impl, suffix):
    """A head branch and a base branch of its own, no pull request yet.

    Every PR-opening call gets a base ref of its own (`bvh/base-<suffix>`), so a
    merge in one call moves that ref and no other, and the pair is unique — a
    host that allows one open pull request per (head, base) is not tripped by a
    call that opens its own PR after the suite already opened one.
    """
    seed = seed_values(impl)
    base_sha = impl.read_head(seed["base_ref"])
    head = seed.get("head_sha")
    if not head or head == base_sha:
        raise SkipCall("the host declares no second commit (`head_sha`), so a "
                       "pull request would have no commit of its own")
    pr_base = "bvh/base-" + suffix
    try:
        impl.create_branch(pr_base, base_sha, "bvh:suite-base-" + suffix)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.BRANCH_EXISTS:
            raise
    name, rev, _base, _sha = _host_branch(impl, suffix)
    return name, rev, pr_base


def _host_pr(impl, suffix):
    """A pull request of its own, with its own base branch.

    Returns the PR's number, its view, and the base ref it was opened into.
    """
    name, rev, pr_base = _host_pair(impl, suffix)
    try:
        number = impl.open_pr(name, pr_base, "the suite", "body",
                              "bvh:suite-pr-" + suffix)
    except ifc.InterfaceRefused as exc:
        raise SkipCall("the host refused a pull request from %s into %s (%s): "
                       "it needs a commit its base does not have; declare "
                       "`head_sha` (a descendant of the base) in "
                       "contract_seed()" % (rev, pr_base, exc.code)) from None
    return number, impl.pr_state(number), pr_base


def _call_read_head(impl):
    return (seed_values(impl)["base_ref"],)


def _call_tree_of(impl):
    return (impl.read_head(seed_values(impl)["base_ref"]),)


def _call_read_blob(impl):
    seed = seed_values(impl)
    path = seed.get("blob_path")
    if not path:
        raise SkipCall("the implementation declares no blob_path")
    return (impl.read_head(seed["base_ref"]), path)


def _call_compare(impl):
    name, _sha, base, _head = _host_branch(impl, "compare")
    return (base, name)


def _call_create_branch(impl):
    return ("bvh/suite-create", _head_rev(impl), "bvh:suite-create")


def _call_update_branch(impl):
    """A branch created at the base head, then moved **forward** to the seed's
    second commit: a real host refuses anything that is not a fast-forward."""
    seed = seed_values(impl)
    base_sha = impl.read_head(seed["base_ref"])
    head = _head_rev(impl)
    name = "bvh/suite-update"
    try:
        impl.create_branch(name, base_sha, "bvh:suite-update-0")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.BRANCH_EXISTS:
            raise
    return (name, head, base_sha, "bvh:suite-update")


def _call_open_pr(impl):
    # the pair only: the call itself opens the one PR on it, so a host that
    # allows one open PR per (head, base) is not refused
    head_ref, _rev, base_ref = _host_pair(impl, "open")
    return (head_ref, base_ref, "the suite", "body", "bvh:suite-open")


def _call_pr_state(impl):
    number, _view, _base = _host_pr(impl, "state")
    return (number,)


def _call_merge(impl):
    number, view, _base = _host_pr(impl, "merge")
    return (number, view.head_sha, view.base_sha, "the suite",
            "bvh:suite-merge")


def _call_post_check(impl):
    _number, view, _base = _host_pr(impl, "check")
    return (view.head_sha, "suites", "success", "the suite", "bvh:suite-check")


def _call_approve(impl):
    number, view, _base = _host_pr(impl, "approve")
    return (number, view.head_sha, "bvh:suite-approve")


def _call_revoke(impl):
    number, _view, _base = _host_pr(impl, "revoke")
    return (number, "bvh:suite-revoke")


def _call_host_lookup(impl):
    _number, _view, _base = _host_pr(impl, "lookup")
    # a host's search can lag its write as a tracker's does (review2 A4)
    _with_wait(impl, lambda: impl.lookup_by_key("bvh:suite-pr-lookup"))
    return ("bvh:suite-pr-lookup",)


def _call_list_prs(impl):
    _number, _view, pr_base = _host_pr(impl, "list")
    return (pr_base,)


def _call_read_pr_comments(impl):
    number, _view, _base = _host_pr(impl, "comments")
    return (number,)


def _call_required_checks(impl):
    return (seed_values(impl)["base_ref"],)


def _call_runs_for_commit(impl):
    seed = seed_values(impl)
    return (seed["repo"], impl.read_head(seed["base_ref"]))


def _call_read_run(impl):
    seed = seed_values(impl)
    run_id = seed.get("run_id")
    if not run_id:
        raise SkipCall("the implementation declares no run_id")
    return (run_id,)


def _call_host_validate(impl):
    number, _view, _base = _host_pr(impl, "validate")
    repo = seed_values(impl)["repo"]
    delivery = ifc.Delivery("written", key="bvh:suite-pr-validate")
    _with_wait(impl, lambda: impl.validate_delivery(repo, number, delivery))
    return (repo, number, delivery)


def _head_rev(impl):
    """The commit a suite branch is created at: the seed's second commit.

    A real host refuses a pull request whose head is its base, so the seed
    should name a second commit (`head_sha`). A host that declares none is
    exercised at the base head — its `open_pr` then has to accept that, which
    is exactly the behaviour a real host must not have.
    """
    seed = seed_values(impl)
    return seed.get("head_sha") or impl.read_head(seed["base_ref"])


def _ticket(impl):
    return seed_values(impl)["ticket_key"]


def _call_read_ticket(impl):
    return (_ticket(impl),)


def _call_list_ready(impl):
    return ({"keys": [_ticket(impl)]},)


def _call_comment(impl):
    return (_ticket(impl), "the body", "bvh:suite-comment")


def _call_transition(impl):
    # CODING -> REVIEW is not in TICKET_TRANSITIONS; VERIFY is
    return (_ticket(impl), "VERIFY", "github:comment:1", "bvh:suite-transition")


def _settle(impl):
    """(seconds to wait for a search, seconds between polls), from the adapter.

    A platform's search can lag a write, so every lookup and listing in the suite
    is polled until a deadline the **adapter** declares (`settle_seconds` in its
    seed, default 0.05 and at most 5 so the suite stays fast); the clock and the
    sleep are the suite's own, never a bare `time.sleep`.
    """
    seeds = seed_values(impl)
    window = float(seeds.get("settle_seconds", 0.05))
    window = max(0.0, min(window, 5.0))
    return window, min(0.02, window / 2 or 0.0)


def _with_wait(impl, call):
    """Call `call` again while it refuses `key_lookup_missing`, within the window.

    Every ask the suite makes — a lookup, a listing, an adapter's own
    `validate_delivery` — may come back before a platform's index has caught up,
    so each is polled inside the adapter's declared `settle_seconds` (review2 A4).
    """
    import time
    window, gap = _settle(impl)
    deadline = time.monotonic() + window
    while True:
        try:
            return call()
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING or time.monotonic() >= deadline:
                raise
            time.sleep(gap)


def _listed(impl, key, intent_key):
    """The comments a listing answers for one intent key, polled (review2 A4)."""
    def ask():
        comments = impl.read_comments(key)
        found = [one for one in comments if one.key == intent_key]
        if not found:
            # a missing key is a lagging listing: ask again inside the window
            raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return found
    try:
        return _with_wait(impl, ask)
    except ifc.InterfaceRefused:
        return []


def _found(impl, intent_key):
    """A lookup that misses is polled within the adapter's own window (LED-4).

    A miss is "not there yet", never "not written": a search can lag a write by
    hundreds of milliseconds, and the adapter says how long its window is.
    """
    import time
    window, gap = _settle(impl)
    deadline = time.monotonic() + window
    while True:
        try:
            return impl.lookup_by_key(intent_key)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise
            if time.monotonic() >= deadline:
                raise
            time.sleep(gap)


def _call_tracker_lookup(impl):
    impl.comment(_ticket(impl), "the body", "bvh:suite-lookup")
    _found(impl, "bvh:suite-lookup")
    return ("bvh:suite-lookup",)


def _call_read_comments(impl):
    impl.comment(_ticket(impl), "the body", "bvh:suite-read-comment")
    return (_ticket(impl),)


def _call_publish_plan(impl):
    key = _ticket(impl)
    try:
        version = impl.read_plan(key).version
    except ifc.InterfaceRefused:
        version = ""
    return (key, _plan(), version, "bvh:suite-plan")


def _call_read_plan(impl):
    key = _ticket(impl)
    try:
        version = impl.read_plan(key).version
    except ifc.InterfaceRefused:
        version = ""
    impl.publish_plan(key, _plan(), version, "bvh:suite-plan-read")
    return (key,)


def _call_set_field(impl):
    key = _ticket(impl)
    field = seed_values(impl).get("field_name") or "assignment"
    version = impl.read_field(key, field).version
    return (key, field, "arguspilot.assignment/v1:nonce-9", version,
            "bvh:suite-field")


def _call_read_field(impl):
    return (_ticket(impl), seed_values(impl).get("field_name") or "assignment")


def _call_host_settings(impl):
    return (seed_values(impl)["base_ref"],)


def _call_tracker_validate(impl):
    key = _ticket(impl)
    delivery = impl.comment(key, "the body", "bvh:suite-validate")
    _with_wait(impl, lambda: impl.validate_delivery(key, delivery))
    return (key, delivery)


def _call_ledger_append(impl):
    return (impl.connection(), _event(event_id="EV-C"), 0)


def memory_connection():
    """A `:memory:` control.db with the real schema, for a test double.

    Opening through `state_schema.open_control` needs a path, so the double gets
    the migrations applied here and the metamarker written; `PRAGMA
    recursive_triggers` is on, as it is on every connection the schema module
    opens, so the guards behave as they do in a file.
    """
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA recursive_triggers=ON")
    for migration in schema.CONTROL_MIGRATIONS:
        for statement in migration.statements:
            conn.execute(statement)
    conn.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', ?)",
                 (str(schema.CONTROL_VERSION),))
    return conn


# The rows a case needs, in one place (F3): an SQLite implementation with
# foreign keys on has them before the first call. `seed` takes the connection a
# ledger hands out, or any object that has one, and is idempotent, so a consumer
# can call it as often as it likes.
SEED_TICKET = "PROJ-1"
SEED_RULING = "D-1"
CLASH_EVENT = "receipt:R-CLASH"


def seed(target):
    """Insert the ticket and the ruling the cases assume; returns the connection."""
    try:
        conn = target.connection() if hasattr(target, "connection") else target
    except ifc.InterfaceRefused:
        return None          # an unimplemented ledger; the calls will say so
    if not hasattr(conn, "execute"):
        # not a store (a fake that answers with a list): the cases will fail on
        # their own terms rather than here
        return conn
    conn.execute("INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
                 "updated_at) VALUES(?, 'the seeded ticket', 'CODING', 't', 't')",
                 (SEED_TICKET,))
    for ruling_id, met in ((SEED_RULING, True), ("D-2", False)):
        conn.execute(
            "INSERT OR IGNORE INTO definitional_rulings(id, question, "
            "owner_verbatim, condition_text, condition_state, "
            "measurement_script_path, measurement_script_sha256, "
            "measurement_script_commit, condition_met_at, condition_evidence, "
            "created_at) VALUES(?, 'what does it mean', 'the owner said', "
            "'when X lands', 'OPEN', 'scripts/measure.py', 'abc', ?, ?, ?, "
            "'t')", (ruling_id, "0" * 40, "t" if met else None,
                     "seeded" if met else None))
        conn.execute("INSERT OR IGNORE INTO ruling_candidates(id, "
                     "definitional_id, candidate_key, label) VALUES(?, ?, 'a', "
                     "'A')", ("C-" + ruling_id, ruling_id))
        conn.execute("INSERT OR IGNORE INTO measurements(id, definitional_id, "
                     "attempt_no, script_path, script_sha256, script_commit, "
                     "run_by, started_at, ended_at, discriminating) VALUES(?, "
                     "?, 0, 'scripts/measure.py', 'abc', ?, 'governor', 't', "
                     "'t', 1)", ("M-" + ruling_id, ruling_id, "0" * 40))
    return conn


# A call with valid arguments must **succeed** and return the declared type.
# None, a bare bool, an empty mapping and any refusal are failures.
CALLS: Tuple[Call, ...] = (
    Call("StateService", "submit", (_request(request_id="REQ-C"),),
         ifc.StateAnswer),
    Call("StateService", "snapshot", (), ifc.Snapshot),
    Call("LeaseStore", "held", (), list),
    Call("LeaseStore", "held_slots", (), list),
    Call("LeaseStore", "acquire", ("worktree", "wt-1", "run-1", (), 60, None),
         ifc.Lease),
    Call("LeaseStore", "add_process", None, ifc.Lease,
         prepare=_call_lease_add_process),
    Call("LeaseStore", "release", None, ifc.Lease,
         prepare=_call_lease_release),
    Call("LeaseStore", "release_overdue", None, ifc.Lease,
         prepare=_call_lease_release_overdue),
    Call("LeaseStore", "reclaim", None, ifc.Lease,
         prepare=_call_lease_reclaim),
    Call("LeaseStore", "overdue", None, list, prepare=_call_overdue),
    Call("LeaseStore", "release_slot", None, ifc.SlotLease,
         prepare=_call_release_slot),
    Call("LeaseStore", "acquire_slot", ("s1/a", "sid-1", None, 60), ifc.SlotLease),
    Call("LeaseStore", "acquire_remote_write", ("example/repo", "run-1", (), 60),
         ifc.Lease),
    Call("ReceiptStore", "issue", (_receipt(receipt_id="R-C"),), ifc.Receipt),
    Call("ReceiptStore", "read", None, ifc.Receipt,
         prepare=_call_receipt_read),
    Call("ReceiptStore", "validate", None, ifc.Receipt,
         prepare=_call_receipt_validate),
    Call("AuthorityRegister", "revision", (), int),
    Call("AuthorityRegister", "grants", ("a-scope",), list),
    Call("AuthorityRegister", "holds", (), list),
    Call("AuthorityRegister", "record_ruling", (_ruling(ruling_id="RU-C"),),
         ifc.Ruling),
    Call("AuthorityRegister", "record_grant", (_grant(grant_id="G-C"),),
         ifc.Grant),
    Call("AuthorityRegister", "require_grant", None, ifc.Grant,
         prepare=_call_require_grant),
    Call("AuthorityRegister", "consume_grant", None, ifc.Grant,
         prepare=_call_consume_grant),
    Call("AuthorityRegister", "place_hold",
         ("hold-scope", "why", "github:comment:1",
          (ifc.HoldPredicate("ticket_status", ticket_key=SEED_TICKET,
                             ticket_state="DONE"),)), ifc.Hold),
    Call("AuthorityRegister", "evaluate_hold", None, ifc.Hold,
         prepare=_call_evaluate_hold),
    Call("AuthorityRegister", "release_hold", None, ifc.Hold,
         prepare=_call_release_hold),
    Call("AuthorityRegister", "record_definitional",
         (ifc.DefinitionalRuling("D-9", "does it", "the owner said",
                                 candidates=("a", "b"),
                                 measurement_script="scripts/measure.py",
                                 measurement_script_sha256="abc",
                                 measurement_script_commit="0" * 40),
          ), ifc.DefinitionalRuling),
    Call("AuthorityRegister", "record_condition_met", ("D-2", "t", "the PR "
                                                       "merged"),
         ifc.DefinitionalRuling),
    Call("AuthorityRegister", "record_relay",
         (ifc.Relay("RL-C", "s", "s", 1, "r", "t", "h"),), ifc.Relay),
    Call("AuthorityRegister", "record_measurement",
         (_measurement(measurement_id="M-C"),), ifc.Measurement),
    Call("AuthorityRegister", "decide_definitional", (SEED_RULING, "a", "github:comment:1"),
         ifc.DefinitionalRuling),
    Call("Ledger", "connection", (), sqlite3.Connection),
    Call("Ledger", "append", None, ifc.Event, prepare=_call_ledger_append),
    Call("Ledger", "events", ("ticket", "PROJ-1"), list),
    # Every success call below builds the branch, the PR, the plan or the
    # comment it reads, through the interface (B2). The only thing it may assume
    # is the seed a host declares: the base branch, one blob, one run, one ticket.
    Call("TrackerAdapter", "read_ticket", None, ifc.TicketView,
         prepare=_call_read_ticket),
    Call("TrackerAdapter", "list_ready", None, list, prepare=_call_list_ready),
    Call("TrackerAdapter", "comment", None, ifc.Delivery,
         prepare=_call_comment),
    Call("TrackerAdapter", "transition", None, ifc.Delivery,
         prepare=_call_transition),
    Call("TrackerAdapter", "lookup_by_key", None, ifc.Found,
         prepare=_call_tracker_lookup),
    Call("TrackerAdapter", "read_comments", None, list,
         prepare=_call_read_comments),
    Call("TrackerAdapter", "publish_plan", None, ifc.Delivery,
         prepare=_call_publish_plan),
    Call("TrackerAdapter", "read_plan", None, ifc.PlanView,
         prepare=_call_read_plan),
    Call("TrackerAdapter", "set_field", None, ifc.Delivery,
         prepare=_call_set_field),
    Call("TrackerAdapter", "read_field", None, ifc.FieldView,
         prepare=_call_read_field),
    Call("TrackerAdapter", "read_settings", (), list),
    Call("TrackerAdapter", "validate_delivery", None, ifc.Delivery,
         prepare=_call_tracker_validate),
    Call("CodeHost", "read_head", None, str, prepare=_call_read_head),
    Call("CodeHost", "tree_of", None, str, prepare=_call_tree_of),
    Call("CodeHost", "read_blob", None, bytes, prepare=_call_read_blob),
    Call("CodeHost", "compare", None, ifc.Compare, prepare=_call_compare),
    Call("CodeHost", "create_branch", None, ifc.RefWrite,
         prepare=_call_create_branch),
    Call("CodeHost", "update_branch", None, ifc.RefWrite,
         prepare=_call_update_branch),
    Call("CodeHost", "open_pr", None, int, prepare=_call_open_pr),
    Call("CodeHost", "pr_state", None, ifc.PrView, prepare=_call_pr_state),
    Call("CodeHost", "merge", None, str, prepare=_call_merge),
    Call("CodeHost", "post_check", None, ifc.Delivery,
         prepare=_call_post_check),
    Call("CodeHost", "approve", None, ifc.Delivery, prepare=_call_approve),
    Call("CodeHost", "revoke_approval", None, ifc.Delivery,
         prepare=_call_revoke),
    Call("CodeHost", "lookup_by_key", None, ifc.Found,
         prepare=_call_host_lookup),
    Call("CodeHost", "list_prs", None, list, prepare=_call_list_prs),
    Call("CodeHost", "read_pr_comments", None, list,
         prepare=_call_read_pr_comments),
    Call("CodeHost", "required_checks", None, list,
         prepare=_call_required_checks),
    Call("CodeHost", "read_settings", None, list, prepare=_call_host_settings),
    Call("CodeHost", "runs_for_commit", None, list,
         prepare=_call_runs_for_commit),
    Call("CodeHost", "read_run", None, ifc.RunView, prepare=_call_read_run),
    Call("CodeHost", "validate_delivery", None, ifc.Delivery,
         prepare=_call_host_validate),
)

# Methods where an empty result is a legitimate answer (and never a refusal).
EMPTY_OK = {
    ("LeaseStore", "held"),
    ("LeaseStore", "held_slots"),
    ("AuthorityRegister", "grants"),
    ("AuthorityRegister", "holds"),
    ("Ledger", "events"),
    ("TrackerAdapter", "list_ready"),
    ("TrackerAdapter", "read_comments"),
    ("CodeHost", "list_prs"),
    ("CodeHost", "read_pr_comments"),
    ("CodeHost", "runs_for_commit"),
    ("CodeHost", "required_checks"),
}

EMPTY_CALLS = {
    ("LeaseStore", "held"): lambda impl: impl.held(),
    ("LeaseStore", "held_slots"): lambda impl: impl.held_slots(),
    ("TrackerAdapter", "list_ready"): lambda impl: impl.list_ready(
        {"keys": ["PROJ-1"]}),
    ("CodeHost", "list_prs"): lambda impl: impl.list_prs("integration/s1"),
    ("CodeHost", "runs_for_commit"): lambda impl: impl.runs_for_commit(
        "example/repo", "0" * 40),
}


# The shape of a returned record, beyond its type.
def _check_answer(tc, value):
    if value.ok:
        tc.assertTrue(value.answered_at,
                      "a successful answer records when it was written")
    else:
        tc.assertTrue(value.code, "a refused answer carries its code")


def _check_settings(tc, value):
    """A settings read is records with a closed state, one per name (CFG-2)."""
    try:
        _check_settings_read("read_settings", value)
    except ContractError as exc:
        tc.fail(str(exc))


SHAPES = {("StateService", "submit"): _check_answer,
          ("TrackerAdapter", "read_settings"): _check_settings,
          ("CodeHost", "read_settings"): _check_settings}


# ---------------------------------------------------------------------------
# The checks.
# ---------------------------------------------------------------------------

def _refusal(tc, expect, exc, case, where):
    if expect == "stub":
        tc.assertEqual(exc.code, ifc.NOT_IMPLEMENTED,
                       f"{where} refused as {exc.code} in stub mode")
        tc.assertTrue(getattr(exc, "owner", ""),
                      f"{where}: the stub refusal names no owner")
        return
    tc.assertNotEqual(exc.code, ifc.NOT_IMPLEMENTED,
                      f"{where} is not implemented "
                      f"(owner {getattr(exc, 'owner', '?')}); a consumer cannot "
                      "rely on it yet")
    # The closed-store codes are implicit on every call (a consumer retries or
    # stops), but they never *excuse* a case: a store that answered
    # `argument_missing` (or `lease_invalid`) to everything would pass every
    # other case. They count only where the case names them.
    if exc.code in ifc.IMPLICIT_REFUSALS.get(case.interface, ())             and exc.code not in (ifc.ARGUMENT_MISSING, ifc.LEASE_INVALID):
        return
    tc.assertIn(exc.code, case.codes,
                f"{where} refused as {exc.code}, documented as {list(case.codes)}")


def check_method_set(tc, interface, impl):
    for method in ifc.INTERFACE_METHODS[interface]:
        with tc.subTest(interface=interface, method=method):
            tc.assertTrue(callable(getattr(impl, method, None)),
                          f"{interface}.{method} is not callable")


def check_documented_refusals(tc, interface, impl, expect="implemented"):
    for case in CASES:
        if case.interface != interface:
            continue
        with tc.subTest(interface=interface, call=case.method, why=case.why):
            try:
                value = getattr(impl, case.method)(*case.args)
            except ifc.InterfaceRefused as exc:
                _refusal(tc, expect, exc, case, f"{interface}.{case.method}")
            except Exception as exc:  # a raw error is not a documented refusal
                tc.fail(f"{interface}.{case.method} raised "
                        f"{type(exc).__name__}: {exc}, not a documented refusal")
            else:
                tc.fail(f"{interface}.{case.method} returned {value!r} instead "
                        f"of refusing ({case.why})")


def check_return_types(tc, interface, impl, expect="implemented"):
    """A valid call must succeed and return the declared type."""
    for call in CALLS:
        if call.interface != interface:
            continue
        with tc.subTest(interface=interface, call=call.method):
            try:
                if expect == "stub":
                    args = (None,)     # a stub refuses whatever it is given
                elif call.prepare is not None:
                    args = call.prepare(impl)
                else:
                    args = call.args
                value = getattr(impl, call.method)(*args)
            except SkipCall as exc:
                if expect == "stub":
                    tc.skipTest(f"{interface}.{call.method}: {exc}")
                tc.fail(f"{interface}.{call.method} needs a seed the "
                        f"implementation does not declare: {exc}")
            except ifc.InterfaceRefused as exc:
                if expect == "stub":
                    tc.assertEqual(exc.code, ifc.NOT_IMPLEMENTED)
                    continue
                tc.fail(f"{interface}.{call.method} refused ({exc.code}) a call "
                        "with valid arguments; a consumer cannot use it")
            except Exception as exc:
                tc.fail(f"{interface}.{call.method} raised {type(exc).__name__}: "
                        f"{exc}")
                continue
            if expect == "stub":
                tc.fail(f"{interface}.{call.method} returned {value!r} in stub "
                        "mode")
            if call.returns is int:
                tc.assertIsInstance(value, int, f"{interface}.{call.method} "
                                                f"returned {value!r}")
                tc.assertNotIsInstance(value, bool, f"{interface}.{call.method} "
                                                    "returned a bool")
            else:
                tc.assertIsInstance(value, call.returns,
                                    f"{interface}.{call.method} returned "
                                    f"{value!r}, not {call.returns.__name__}")
            shape = SHAPES.get((interface, call.method))
            if shape is not None:
                shape(tc, value)


def _fresh(impl, factory, interface):
    """A new implementation for one scenario (D3)."""
    if factory is not None:
        return factory()
    if impl is not None:
        try:
            return type(impl)()
        except Exception:  # a constructor that needs arguments
            return impl
    return None


def _require_seeds(impl, interface):
    """The seeds this interface reads, all present and non-empty (review2 A2)."""
    seeds = seed_values(impl)
    for name in SEED_REQUIRED.get(interface, ()):
        value = seeds.get(name)
        if value is None or value == "" or (isinstance(value, (list, tuple, dict))
                                            and not value):
            raise ContractError(f"the fixture declares no `{name}` (or an empty "
                                f"one), and the checks that read it would vanish "
                                f"in silence")


def check_scenarios(tc, interface, impl=None, factory=None):
    for scenario in SCENARIOS:
        if scenario.interface != interface:
            continue
        with tc.subTest(interface=interface, scenario=scenario.name):
            fresh = _fresh(impl, factory, interface)
            try:
                _require_seeds(fresh, interface)
                scenario.run(fresh)
            except ContractError as exc:
                tc.fail(str(exc))
            except SkipCall as exc:
                tc.fail(f"scenario {scenario.name!r} needs a seed the "
                        f"implementation does not declare: {exc}")
            except ifc.InterfaceRefused as exc:
                tc.fail(f"scenario {scenario.name!r} met {exc.code}: {exc.detail}")
            except Exception as exc:
                tc.fail(f"scenario {scenario.name!r} raised "
                        f"{type(exc).__name__}: {exc}")


def check_interface(tc, interface, impl=None, expect="implemented", factory=None):
    """The whole contract for one implementation.

    `impl` is an instance and/or `factory` a zero-argument callable; scenarios
    run on a fresh implementation from the factory (or a new instance of the
    impl's class), one each.
    """
    if expect not in ("implemented", "stub"):
        raise ValueError(f"unknown expectation {expect!r}")
    if impl is None and factory is None:
        raise ValueError("check_interface needs an impl or a factory")
    target = impl if impl is not None else factory()
    if expect == "implemented" and hasattr(target, "connection"):
        seed(target)
    check_method_set(tc, interface, target)
    check_documented_refusals(tc, interface, target, expect=expect)
    check_return_types(tc, interface, target, expect=expect)
    if expect == "implemented":
        check_scenarios(tc, interface, impl=impl, factory=factory)


def check_all_stubs(tc):
    """Every stub refuses every call; the mode `core/tests` runs today."""
    for interface in ifc.STUBS:
        check_interface(tc, interface, ifc.stub(interface), expect="stub")


def documented_without_case():
    """[(interface, method, code)] a caller may meet but no test can provoke."""
    out = []
    covered = {}
    for case in CASES:
        covered.setdefault((case.interface, case.method), set()).update(case.codes)
    for scenario in SCENARIOS:
        for code in scenario.codes:
            for method, codes in ifc.DOCUMENTED_REFUSALS[scenario.interface].items():
                if code in codes:
                    covered.setdefault((scenario.interface, method), set()).add(code)
    for interface, methods in ifc.DOCUMENTED_REFUSALS.items():
        for method, codes in methods.items():
            for code in codes:
                if code == ifc.NOT_IMPLEMENTED:
                    continue
                if code in ifc.IMPLICIT_REFUSALS.get(interface, ()):
                    continue
                if code not in covered.get((interface, method), set()):
                    out.append((interface, method, code))
    return sorted(out)


def undocumented_cases():
    """[(interface, method, code)] a case expects but the interface forbids."""
    out = []
    for case in CASES:
        documented = ifc.DOCUMENTED_REFUSALS.get(case.interface, {})
        if case.method not in documented:
            out.append((case.interface, case.method, "method not documented"))
            continue
        for code in case.codes:
            if code in ifc.IMPLICIT_REFUSALS.get(case.interface, ()):
                continue
            if code not in documented[case.method]:
                out.append((case.interface, case.method, code))
    return sorted(out)
