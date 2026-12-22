#!/usr/bin/env python3
"""contract_suite — what a consumer runs against any implementation.

The interfaces in `core/interfaces.py` are only an interface if a second party
can check an implementation against them. This module is that check. A consumer
calls one function per interface:

    from contract_suite import check_interface
    check_interface(self, "ReceiptStore", MyReceiptStore(), expect="implemented")

Four things are checked, and each can fail:

  1. the method set is the documented set;
  2. every documented invalid call refuses with a code the interface lists, and
     **every documented code has a case or a scenario that provokes it** —
     `documented_without_case()` names any code a caller could meet but no test
     can show;
  3. a call with valid arguments returns the declared type, or refuses with a
     documented code: `None`, a bare `False` and an empty mapping are failures;
  4. stateful scenarios: a second lease refused, a release that really releases,
     a differing tree rejected, a grant consumed once, a base that moved.

`expect="implemented"` fails on `not_implemented` **anywhere**, so a half-wired
implementation cannot pass by refusing. `expect="stub"` is the mode for the
unimplemented stubs: every call must raise `not_implemented` naming the package
that owes it, and nothing may return.

Stdlib only, Python 3.10.
"""
import os
import sys
from typing import Any, Callable, Dict, List, NamedTuple, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402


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
    args: Tuple[Any, ...]
    returns: type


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
              "source_id": "C-1", "source_kind": "owner_comment"}
    values.update(overrides)
    return ifc.Grant(**values)


def _ruling(**overrides):
    values = {"ruling_id": "RU-1", "kind": "directive", "text": "do the thing",
              "text_hash": "h", "source_id": "C-1", "author_kind": "owner"}
    values.update(overrides)
    return ifc.Ruling(**values)


def _measurement(**overrides):
    values = {"measurement_id": "M-1", "definitional_id": "D-1", "attempt_no": 1,
              "script_path": "scripts/measure.py", "script_sha256": "abc",
              "script_commit": "0" * 40, "run_by": "governor",
              "started_at": "2026-12-21T00:00:00",
              "ended_at": "2026-12-21T00:01:00", "discriminating": True}
    values.update(overrides)
    return ifc.Measurement(**values)


def _plan(**overrides):
    values = {"locator": "comment:1", "digest": "d", "version": "v1"}
    values.update(overrides)
    return ifc.PlanView(**values)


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
    Case("LeaseStore", "release", ("", "run-1", None), (ifc.ARGUMENT_MISSING,),
         "release names the lease"),
    Case("LeaseStore", "release", ("no-such-lease", "run-1", None),
         (ifc.LEASE_NOT_HELD,), "an unknown lease is not the caller's"),
    Case("LeaseStore", "add_process",
         ("no-such-lease", ifc.ProcessIdentity(1, "1"), None),
         (ifc.LEASE_NOT_HELD,), "an unknown lease holds no process"),
    Case("LeaseStore", "reclaim", ("no-such-lease", ()), (ifc.LEASE_NOT_HELD,),
         "an unknown lease cannot be reclaimed"),
    Case("LeaseStore", "release_overdue", ("L-1", "", "expired", ()),
         (ifc.ARGUMENT_MISSING,), "the lead is named"),
    Case("LeaseStore", "release_overdue", ("no-such-lease", "lead", "expired",
                                           ()),
         (ifc.LEASE_NOT_HELD,), "an unknown lease is not the lead's to release"),
    Case("LeaseStore", "reclaim", ("", ()), (ifc.ARGUMENT_MISSING,),
         "reclaim names the lease"),
    Case("LeaseStore", "acquire_remote_write", ("", "run-1",
                                                (ifc.ProcessIdentity(1, "1"),), 60),
         (ifc.LEASE_INVALID, ifc.ARGUMENT_MISSING), "a repo key is required"),
    Case("LeaseStore", "acquire_slot", ("", "sid", None, 60),
         (ifc.ARGUMENT_MISSING,), "a slot names its lane"),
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
    Case("AuthorityRegister", "record_grant",
         (_grant(source_kind="relay", relay_session="s", relay_seq=1),),
         (ifc.GRANT_RELAY_ACTIVE,), "a relay grant approves nothing"),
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
    Case("AuthorityRegister", "place_hold", ("s1", "reason", "C-1", ()),
         (ifc.HOLD_PREDICATE_REQUIRED,), "a hold with no release predicate"),
    Case("AuthorityRegister", "place_hold",
         ("s1", "reason", "C-1", (ifc.HoldPredicate(predicate_type="expression"),)),
         (ifc.PREDICATE_EXPRESSION,), "a free expression is not a predicate"),
    Case("AuthorityRegister", "place_hold", ("", "reason", "C-1",
                                             (ifc.HoldPredicate("time", due_at="t"),)),
         (ifc.ARGUMENT_MISSING,), "a hold names its scope"),
    Case("AuthorityRegister", "evaluate_hold", ("no-such-hold", {}),
         (ifc.ARGUMENT_MISSING,), "an unknown hold is refused"),
    Case("AuthorityRegister", "record_definitional",
         (ifc.DefinitionalRuling("D-1", "q", "the rule",
                                 candidates=("a", "b")),),
         (ifc.MEASUREMENT_UNREGISTERED,), "no registered measurement script"),
    Case("AuthorityRegister", "record_measurement",
         (_measurement(discriminating=False, refused_reason=None),),
         (ifc.MEASUREMENT_NOT_DISCRIMINATING,),
         "one result for every candidate is refused"),
    Case("AuthorityRegister", "record_measurement",
         (_measurement(ended_at=None, refused_reason=None),),
         (ifc.MEASUREMENT_REFUSED,), "a run that never ended is not a result"),
    Case("AuthorityRegister", "record_measurement",
         (_measurement(measurement_id=""),), (ifc.ARGUMENT_MISSING,),
         "a measurement has an id"),
    Case("AuthorityRegister", "record_definitional",
         (ifc.DefinitionalRuling("", "q", "the rule", candidates=("a",),
                                 measurement_script="s.py",
                                 measurement_script_sha256="abc",
                                 measurement_script_commit="c"),),
         (ifc.ARGUMENT_MISSING,), "a definitional ruling has an id"),
    Case("AuthorityRegister", "decide_definitional", ("R-1", "", "C-1"),
         (ifc.ARGUMENT_MISSING,), "a decision names its candidate"),
    # --- Ledger
    Case("Ledger", "append", (_event(event_id=""), 0), (ifc.ARGUMENT_MISSING,),
         "an event has an id"),
    Case("Ledger", "append", (_event(state_from="DONE", state_to="CODING"), 0),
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
    Case("TrackerAdapter", "transition", ("PROJ-1", "MERGED", "C-1", "bvh:x"),
         (ifc.ILLEGAL_TRANSITION,), "the closed ticket vocabulary"),
    Case("TrackerAdapter", "transition", ("PROJ-1", "REVIEW", "C-1", ""),
         (ifc.INTENT_KEY_REQUIRED,), "a transition carries its key"),
    Case("TrackerAdapter", "transition", ("", "REVIEW", "C-1", "bvh:x"),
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
    Case("CodeHost", "merge", (1, "", "base", "m", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a merge names its expected head"),
    Case("CodeHost", "merge", (1, "head", "base", "m", ""),
         (ifc.INTENT_KEY_REQUIRED,), "a merge carries its key"),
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
    Case("CodeHost", "merge", (1, "head", "", "m", "bvh:x"),
         (ifc.ARGUMENT_MISSING,), "a merge names its expected base"),
    Case("CodeHost", "required_checks", ("",), (ifc.ARGUMENT_MISSING,),
         "required checks are read by ref"),
    Case("CodeHost", "runs_for_commit", ("example/repo", ""),
         (ifc.ARGUMENT_MISSING,), "a run is read for a commit"),
    Case("CodeHost", "read_run", ("",), (ifc.ARGUMENT_MISSING,),
         "a run is read by id"),
    Case("CodeHost", "validate_delivery", ("", 0, None), (ifc.ARGUMENT_MISSING,),
         "a delivery is validated against something"),
)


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


def _scenario_hold_release(impl):
    hold = impl.place_hold("s1", "a reason", "C-1",
                           (ifc.HoldPredicate(predicate_type="ticket_status",
                                              ticket_key="PROJ-1",
                                              ticket_state="DONE"),))
    if not isinstance(hold, ifc.Hold) or len(hold.predicates) != 1:
        raise ContractError(f"place_hold returned {hold!r}")
    unmet = impl.evaluate_hold(hold.hold_id,
                               {"ticket_status": {"PROJ-1": "CODING"}})
    if unmet.state != "held":
        raise ContractError(f"an unmet predicate released the hold: {unmet!r}")
    missing = impl.evaluate_hold(hold.hold_id, {})
    if missing.state != "held":
        raise ContractError("a missing fact counted as met")
    met = impl.evaluate_hold(hold.hold_id, {"ticket_status": {"PROJ-1": "DONE"}})
    if met.state != "released":
        raise ContractError(f"a met predicate did not release: {met!r}")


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
        impl.decide_definitional("D-9", "a", "C-1")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.ADJUDICATION_OPEN:
            raise ContractError(f"an unmet condition refused as {exc.code}")
    else:
        raise ContractError("an unmet condition was decided")


def _scenario_ledger_cas(impl):
    first = impl.append(_event(event_id="EV-1", state_from="CODING",
                               state_to="VERIFY", revision_before=1,
                               revision_after=2), 1)
    if not isinstance(first, ifc.Event):
        raise ContractError(f"append returned {first!r}")
    try:
        impl.append(_event(event_id="EV-2", revision_before=1,
                           revision_after=3), 1)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.STALE_REVISION:
            raise ContractError(f"a stale revision refused as {exc.code}")
    else:
        raise ContractError("a stale expected revision was accepted")
    try:
        impl.append(_event(event_id="EV-1"), 2)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.DUPLICATE_EVENT:
            raise ContractError(f"a duplicate id refused as {exc.code}")
    else:
        raise ContractError("a duplicate event id was accepted")


def _scenario_branch_and_merge(impl):
    written = impl.create_branch("topic-1", "rev-1", "bvh:1")
    if not isinstance(written, ifc.RefWrite):
        raise ContractError(f"create_branch returned {written!r}")
    try:
        impl.create_branch("topic-1", "rev-1", "bvh:2")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.BRANCH_EXISTS:
            raise ContractError(f"an existing branch refused as {exc.code}")
    else:
        raise ContractError("an existing branch was created again")
    number = impl.open_pr("topic-1", "integration/s1", "t", "b", "bvh:3")
    if not isinstance(number, int):
        raise ContractError(f"open_pr returned {number!r}")
    state = impl.pr_state(number)
    if not isinstance(state, ifc.PrView):
        raise ContractError(f"pr_state returned {state!r}")
    try:
        impl.merge(number, state.head_sha, "another-base", "m", "bvh:4")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.BASE_MOVED:
            raise ContractError(f"a moved base refused as {exc.code}")
    else:
        raise ContractError("a merge on another base was accepted")
    try:
        impl.merge(number, "another-head", state.base_sha, "m", "bvh:5")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.HEAD_MOVED:
            raise ContractError(f"a moved head refused as {exc.code}")
    else:
        raise ContractError("a merge on another head was accepted")


SCENARIOS: Tuple[Scenario, ...] = (
    Scenario("StateService", "a request id is used once", _scenario_state_ids,
             (ifc.REQUEST_ID_REUSED,)),
    Scenario("LeaseStore", "one holder, and a release that frees",
             _scenario_lease_exclusive, (ifc.LEASE_HELD,)),
    Scenario("LeaseStore", "a child alive or unreadable holds the lease",
             _scenario_lease_children,
             (ifc.LEASE_CHILD_ALIVE, ifc.LEASE_CHILD_UNREADABLE)),
    Scenario("ReceiptStore", "a differing tree is rejected", _scenario_receipt_tree,
             (ifc.RECEIPT_TREE_MISMATCH,)),
    Scenario("AuthorityRegister", "a grant passes one action", _scenario_grant_once,
             (ifc.GRANT_CONSUMED,)),
    Scenario("AuthorityRegister", "an expired grant authorises nothing",
             _scenario_grant_expired, (ifc.GRANT_EXPIRED,)),
    Scenario("AuthorityRegister", "a hold releases only on its predicates",
             _scenario_hold_release, ()),
    Scenario("AuthorityRegister", "a conditional adjudication stays open",
             _scenario_adjudication_open, (ifc.ADJUDICATION_OPEN,)),
    Scenario("Ledger", "one event per revision, one per id", _scenario_ledger_cas,
             (ifc.STALE_REVISION, ifc.DUPLICATE_EVENT)),
    Scenario("CodeHost", "a branch is created once, a merge is pinned",
             _scenario_branch_and_merge,
             (ifc.BRANCH_EXISTS, ifc.BASE_MOVED, ifc.HEAD_MOVED)),
)

# A call with valid arguments must return the declared type (or a documented
# refusal). `None`, a bare bool and an empty mapping are failures.
CALLS: Tuple[Call, ...] = (
    Call("StateService", "submit", (_request(request_id="REQ-C"),),
         ifc.StateAnswer),
    Call("StateService", "snapshot", (), ifc.Snapshot),
    Call("LeaseStore", "held", (), list),
    Call("LeaseStore", "acquire", ("worktree", "wt-1", "run-1", (), 60, None),
         ifc.Lease),
    Call("LeaseStore", "acquire_slot", ("s1/a", "sid-1", None, 60), ifc.SlotLease),
    Call("LeaseStore", "acquire_remote_write", ("example/repo", "run-1", (), 60),
         ifc.Lease),
    Call("ReceiptStore", "issue", (_receipt(receipt_id="R-C"),), ifc.Receipt),
    Call("AuthorityRegister", "revision", (), int),
    Call("AuthorityRegister", "grants", ("a-scope",), list),
    Call("AuthorityRegister", "record_ruling", (_ruling(ruling_id="RU-C"),),
         ifc.Ruling),
    Call("AuthorityRegister", "record_relay",
         (ifc.Relay("RL-C", "s", "s", 1, "r", "t", "h"),), ifc.Relay),
    Call("AuthorityRegister", "record_measurement",
         (_measurement(measurement_id="M-C", ended_at="2026-12-21T00:01:00",
                       results={"a": 1, "b": 2}, discriminating=True),),
         ifc.Measurement),
    Call("Ledger", "append", (_event(event_id="EV-C"), 0), ifc.Event),
    Call("Ledger", "events", ("ticket", "PROJ-1"), list),
    Call("TrackerAdapter", "list_ready", ({"keys": ["PROJ-1"]},), list),
    Call("TrackerAdapter", "comment", ("PROJ-1", "body", "bvh:10"), ifc.Delivery),
    Call("TrackerAdapter", "transition", ("PROJ-1", "REVIEW", "C-1", "bvh:11"),
         ifc.Delivery),
    Call("TrackerAdapter", "read_comments", ("PROJ-1",), list),
    Call("TrackerAdapter", "publish_plan", ("PROJ-1", _plan(), "v1", "bvh:12"),
         ifc.Delivery),
    Call("TrackerAdapter", "read_plan", ("PROJ-1",), ifc.PlanView),
    Call("TrackerAdapter", "validate_delivery",
         ("PROJ-1", ifc.Delivery("written", key="bvh:10")), ifc.Delivery),
    Call("CodeHost", "read_head", ("main",), str),
    Call("CodeHost", "tree_of", ("main",), str),
    Call("CodeHost", "read_blob", ("main", "AGENTS.md"), bytes),
    Call("CodeHost", "compare", ("integration/s1", "topic"), ifc.Compare),
    Call("CodeHost", "update_branch", ("topic-2", "rev", "old", "bvh:13"),
         ifc.RefWrite),
    Call("CodeHost", "post_check", ("sha", "bar", "success", "s", "bvh:14"),
         ifc.Delivery),
    Call("CodeHost", "approve", (1, "head", "bvh:15"), ifc.Delivery),
    Call("CodeHost", "revoke_approval", (1, "bvh:16"), ifc.Delivery),
    Call("CodeHost", "required_checks", ("integration/s1",), list),
    Call("CodeHost", "runs_for_commit", ("example/repo", "0" * 40), list),
    Call("CodeHost", "read_run", ("run-1",), ifc.RunView),
    Call("CodeHost", "validate_delivery",
         ("example/repo", 1, ifc.Delivery("written", key="bvh:15")), ifc.Delivery),
)

# Methods where an empty result is a legitimate answer (and never a refusal).
EMPTY_OK = {
    ("LeaseStore", "held"),
    ("AuthorityRegister", "grants"),
    ("Ledger", "events"),
    ("TrackerAdapter", "list_ready"),
    ("TrackerAdapter", "read_comments"),
    ("CodeHost", "runs_for_commit"),
    ("CodeHost", "required_checks"),
}


# The shape of a returned record, beyond its type: an answer that refuses must
# name its code, and an answer that succeeds must say when.
def _check_answer(tc, value):
    if value.ok:
        tc.assertTrue(value.answered_at,
                      "a successful answer records when it was written")
    else:
        tc.assertTrue(value.code, "a refused answer carries its code")


SHAPES = {("StateService", "submit"): _check_answer}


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
    if exc.code in ifc.IMPLICIT_REFUSALS.get(case.interface, ()):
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
    for call in CALLS:
        if call.interface != interface:
            continue
        with tc.subTest(interface=interface, call=call.method):
            try:
                value = getattr(impl, call.method)(*call.args)
            except ifc.InterfaceRefused as exc:
                if expect == "stub":
                    tc.assertEqual(exc.code, ifc.NOT_IMPLEMENTED)
                    continue
                tc.assertNotEqual(exc.code, ifc.NOT_IMPLEMENTED,
                                  f"{interface}.{call.method} is not implemented")
                implicit = ifc.IMPLICIT_REFUSALS.get(interface, ())
                if exc.code not in implicit:
                    tc.assertIn(exc.code,
                                ifc.DOCUMENTED_REFUSALS[interface][call.method],
                                f"{interface}.{call.method} refused as "
                                f"{exc.code}, which is not documented for it")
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


def check_scenarios(tc, interface, impl):
    for scenario in SCENARIOS:
        if scenario.interface != interface:
            continue
        with tc.subTest(interface=interface, scenario=scenario.name):
            try:
                scenario.run(impl)
            except ContractError as exc:
                tc.fail(str(exc))
            except ifc.InterfaceRefused as exc:
                tc.fail(f"scenario {scenario.name!r} met {exc.code}: {exc.detail}")


def check_interface(tc, interface, impl, expect="implemented"):
    """The whole contract for one implementation."""
    if expect not in ("implemented", "stub"):
        raise ValueError(f"unknown expectation {expect!r}")
    check_method_set(tc, interface, impl)
    check_documented_refusals(tc, interface, impl, expect=expect)
    check_return_types(tc, interface, impl, expect=expect)
    if expect == "implemented":
        check_scenarios(tc, interface, impl)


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
            if code not in documented[case.method]:
                out.append((case.interface, case.method, code))
    return sorted(out)
