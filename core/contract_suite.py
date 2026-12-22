#!/usr/bin/env python3
"""contract_suite — what a consumer runs against any implementation.

The interfaces in `core/interfaces.py` are only an interface if a second party
can check an implementation against them. This module is that check. A consumer
calls one function per interface:

    from contract_suite import check_interface
    check_interface(self, "ReceiptStore", MyReceiptStore(), expect="implemented")

Three things are checked:

  1. the method set is the documented set;
  2. every documented invalid call refuses with a code the interface lists —
     and an implementation that answers instead of refusing fails, which is the
     control that keeps this suite from being vacuous;
  3. where a real implementation exists, one stateful scenario per interface
     (a second lease refused, a differing tree rejected, a hold released only
     when every typed predicate is met).

`expect="stub"` is the mode for the unimplemented stubs: every call must raise
`not_implemented` naming the package that owes it, and nothing may return. The
suite is run in both modes by `core/tests/test_contract_suite.py`, and against
deliberately permissive fakes to show it can fail.

Stdlib only, Python 3.10.
"""
import os
import sys
from typing import Any, Callable, Dict, List, NamedTuple, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402


class ContractError(AssertionError):
    """An implementation failed the contract; the message names the point."""


class Case(NamedTuple):
    method: str
    args: Tuple[Any, ...]
    codes: Tuple[str, ...]
    why: str


def _request(**overrides):
    values = {"request_id": "REQ-1", "sid": "sid", "verb": "status",
              "register_revision": 1}
    values.update(overrides)
    return ifc.StateRequest(**values)


def _receipt(**overrides):
    values = {
        "receipt_id": "R-1", "ticket_key": "PROJ-1", "acceptance_item": "row 16",
        "assignment_id": "A-1", "provider_kind": "session", "provider_id": "sid",
        "input_hash": "in", "artifact_hash": "art", "tree_hash": "tree",
        "observed_tree_hash": "tree", "terminal_status": "passed",
        "verified_tree": "tree", "issued_by": "governor",
        "issued_at": "2026-12-21T00:00:00", "usage_state": "unknown",
        "evidence_hash": "ev",
    }
    values.update(overrides)
    return ifc.Receipt(**values)


# Every documented invalid call, with the codes the interface says it may raise.
REFUSAL_CASES: Dict[str, Tuple[Case, ...]] = {
    "StateService": (
        Case("submit", (_request(register_revision=-1),), (ifc.STALE_REVISION,),
             "a request may not carry a negative register revision"),
        Case("submit", (_request(verb=""),), (ifc.REQUEST_INVALID,),
             "a request without a verb is not a request"),
    ),
    "LeaseStore": (
        Case("acquire", ("suite", "", "run-1", (), 60, None),
             (ifc.LEASE_INVALID, ifc.ARGUMENT_MISSING),
             "a lease with no scope is not a lease"),
        Case("acquire", ("widget", "scope-1", "run-1", (), 60, None),
             (ifc.LEASE_INVALID,), "a lease kind outside the closed list"),
        Case("release", ("", "run-1"), (ifc.ARGUMENT_MISSING,),
             "release names the lease it releases"),
    ),
    "ReceiptStore": (
        Case("issue", (_receipt(artifact_hash=""),), (ifc.RECEIPT_INCOMPLETE,),
             "an evidence field may not be empty"),
        Case("validate", ("", ""), (ifc.ARGUMENT_MISSING, ifc.RECEIPT_INCOMPLETE),
             "validate names a receipt and a tree"),
    ),
    "AuthorityRegister": (
        Case("place_hold", ("s1", "reason", "C-1", ()),
             (ifc.HOLD_PREDICATE_REQUIRED,),
             "a hold with no release predicate is not a hold"),
        Case("place_hold", ("s1", "reason", "C-1",
                            (ifc.HoldPredicate(predicate_type="expression"),)),
             (ifc.PREDICATE_EXPRESSION,),
             "a free expression is not a release predicate"),
        Case("require_grant", ("",), (ifc.ARGUMENT_MISSING, ifc.GRANT_MISSING),
             "a grant is required for a named scope"),
        Case("decide_definitional", ("R-1", "", "C-1"),
             (ifc.ARGUMENT_MISSING,),
             "a decision names its candidate"),
    ),
    "TrackerAdapter": (
        Case("read_ticket", ("",), (ifc.ARGUMENT_MISSING,),
             "a ticket is read by key"),
        Case("comment", ("", "", ""), (ifc.ARGUMENT_MISSING,),
             "a comment names its ticket, body and intent key"),
        Case("transition", ("PROJ-1", "MERGED", "C-1", "bvh:x"),
             (ifc.ILLEGAL_TRANSITION,),
             "the adapter speaks the ledger's closed ticket vocabulary"),
        Case("validate_delivery", ("PROJ-1", None), (ifc.ARGUMENT_MISSING,),
             "a delivery is validated against what was expected"),
    ),
    "CodeHost": (
        Case("pr_state", ("", 0), (ifc.ARGUMENT_MISSING,),
             "a PR is read by repo and number"),
        Case("runs_for_commit", ("example/repo", ""), (ifc.ARGUMENT_MISSING,),
             "a run is read for a commit"),
        Case("merge_state", ("", 0), (ifc.ARGUMENT_MISSING,),
             "a merge state is read by repo and number"),
        Case("validate_delivery", ("", 0, None), (ifc.ARGUMENT_MISSING,),
             "a delivery is validated against what was expected"),
    ),
}

# Methods where an empty result is a legitimate answer (and never a refusal).
EMPTY_OK = {
    ("LeaseStore", "held"),
    ("AuthorityRegister", "grants"),
    ("TrackerAdapter", "list_ready"),
    ("CodeHost", "runs_for_commit"),
}

EMPTY_CALLS = {
    ("LeaseStore", "held"): lambda impl: impl.held(),
    ("TrackerAdapter", "list_ready"): lambda impl: impl.list_ready({}),
    ("CodeHost", "runs_for_commit"): lambda impl: impl.runs_for_commit(
        "example/repo", "0" * 40),
}


# ---------------------------------------------------------------------------
# The stateful scenarios: the behaviour an implementation owes, not only its
# input validation. Each raises ContractError with the point that failed.
# ---------------------------------------------------------------------------

def _scenario_lease_is_exclusive(impl):
    first = impl.acquire("suite", "scope-1", "run-1",
                         (ifc.ProcessIdentity.current(),), 60, None)
    if not isinstance(first, ifc.Lease) or first.state != "held":
        raise ContractError(f"acquire returned {first!r}, not a held Lease")
    try:
        impl.acquire("suite", "scope-1", "run-2", (), 60, None)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise ContractError(f"a second lease refused as {exc.code}, "
                                f"not {ifc.LEASE_HELD}")
    else:
        raise ContractError("a second lease on a held scope was granted")
    try:
        impl.release(first.lease_id, "run-2")
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_NOT_HELD:
            raise ContractError(f"release by another owner refused as {exc.code}")
    else:
        raise ContractError("release by another owner succeeded")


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


def _scenario_hold_release_points(impl):
    hold = impl.place_hold("s1", "a reason", "C-1",
                           (ifc.HoldPredicate(predicate_type="ticket_status",
                                              ticket_key="PROJ-1",
                                              ticket_state="DONE"),))
    if not isinstance(hold, ifc.Hold) or len(hold.predicates) != 1:
        raise ContractError(f"place_hold returned {hold!r}")
    unmet = impl.evaluate_hold(hold.hold_id, {"ticket_status": {"PROJ-1": "CODING"}})
    if unmet.state != "held":
        raise ContractError(f"an unmet predicate released the hold: {unmet!r}")
    met = impl.evaluate_hold(hold.hold_id, {"ticket_status": {"PROJ-1": "DONE"}})
    if met.state != "released":
        raise ContractError(f"a met predicate did not release the hold: {met!r}")


def _scenario_state_answer(impl):
    answer = impl.submit(_request(request_id="REQ-9", verb="status"))
    if not isinstance(answer, ifc.StateAnswer) or answer.request_id != "REQ-9":
        raise ContractError(f"submit returned {answer!r} for REQ-9")


SCENARIOS: Dict[str, Tuple[Callable[[Any], None], ...]] = {
    "StateService": (_scenario_state_answer,),
    "LeaseStore": (_scenario_lease_is_exclusive,),
    "ReceiptStore": (_scenario_receipt_tree,),
    "AuthorityRegister": (_scenario_hold_release_points,),
    "TrackerAdapter": (),
    "CodeHost": (),
}


# ---------------------------------------------------------------------------
# The checks.
# ---------------------------------------------------------------------------

def check_method_set(tc, interface, impl):
    """Every documented method exists and can be called."""
    documented = ifc.INTERFACE_METHODS[interface]
    for method in documented:
        with tc.subTest(interface=interface, method=method):
            tc.assertTrue(callable(getattr(impl, method, None)),
                          f"{interface}.{method} is not callable")


def check_documented_refusals(tc, interface, impl, expect="implemented"):
    """Each documented invalid call refuses with a documented code.

    In `expect="stub"` mode the only accepted code is `not_implemented`, and it
    must name the package that owns the implementation. In `expect="implemented"`
    mode `not_implemented` is a failure: a half-wired implementation does not
    pass by refusing.
    """
    cases = REFUSAL_CASES[interface]
    for case in cases:
        with tc.subTest(interface=interface, call=case.method, why=case.why):
            try:
                value = getattr(impl, case.method)(*case.args)
            except ifc.InterfaceRefused as exc:
                if expect == "stub":
                    tc.assertEqual(exc.code, ifc.NOT_IMPLEMENTED,
                                   f"{case.method} refused as {exc.code} in stub mode")
                    tc.assertTrue(getattr(exc, "owner", ""),
                                  "the stub refusal names no owner")
                else:
                    tc.assertNotEqual(
                        exc.code, ifc.NOT_IMPLEMENTED,
                        f"{interface}.{case.method} is not implemented "
                        f"(owner {getattr(exc, 'owner', '?')}); a consumer cannot "
                        "rely on it yet")
                    tc.assertIn(exc.code, case.codes,
                                f"{case.method} refused as {exc.code}, documented "
                                f"as {list(case.codes)}")
            else:
                tc.fail(f"{interface}.{case.method} returned {value!r} instead of "
                        f"refusing ({case.why})")


def check_empty_is_declared(tc, interface, impl, expect="implemented"):
    """An empty result is legitimate only where the interface says so."""
    for (name, method), call in EMPTY_CALLS.items():
        if name != interface:
            continue
        with tc.subTest(interface=interface, call=method):
            if (name, method) not in EMPTY_OK:
                tc.fail(f"{name}.{method} is not declared to return empty")
            try:
                value = call(impl)
            except ifc.InterfaceRefused as exc:
                if expect == "stub":
                    tc.assertEqual(exc.code, ifc.NOT_IMPLEMENTED)
                    continue
                tc.assertIn(exc.code, ifc.DOCUMENTED_REFUSALS[name][method])
                continue
            tc.assertIsInstance(value, (list, tuple),
                                f"{name}.{method} returned {value!r}, not a list")


def check_scenarios(tc, interface, impl):
    for scenario in SCENARIOS.get(interface, ()):
        with tc.subTest(interface=interface, scenario=scenario.__name__):
            try:
                scenario(impl)
            except ContractError as exc:
                tc.fail(str(exc))


def check_interface(tc, interface, impl, expect="implemented"):
    """The whole contract for one implementation.

    `expect` is "implemented" (the default) or "stub" for the refusing stubs.
    """
    if expect not in ("implemented", "stub"):
        raise ValueError(f"unknown expectation {expect!r}")
    check_method_set(tc, interface, impl)
    check_documented_refusals(tc, interface, impl, expect=expect)
    check_empty_is_declared(tc, interface, impl, expect=expect)
    if expect == "implemented":
        check_scenarios(tc, interface, impl)


def check_all_stubs(tc):
    """Every stub refuses every call; the mode `core/tests` runs today."""
    for interface in ifc.STUBS:
        check_interface(tc, interface, ifc.stub(interface), expect="stub")


def undocumented_cases():
    """Cases whose expected code is not in the interface's documented list."""
    out = []
    for interface, cases in REFUSAL_CASES.items():
        documented = ifc.DOCUMENTED_REFUSALS[interface]
        for case in cases:
            if case.method not in documented:
                out.append((interface, case.method, "method not documented"))
                continue
            for code in case.codes:
                if code not in documented[case.method]:
                    out.append((interface, case.method, code))
    return out
