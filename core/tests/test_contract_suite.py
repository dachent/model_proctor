#!/usr/bin/env python3
"""The contract suite must be passable, and must fail the fakes it exists for.

A contract test that every implementation passes is decoration. This suite
shows both directions:

  * a small in-memory implementation ("bench") of each interface passes in
    `implemented` mode — so the contract is satisfiable, not impossible;
  * six deliberately wrong implementations (permissive, empty, wrong code,
    half-wired, wrong method set) each fail, so the suite has teeth;
  * every stub refuses every call in `stub` mode, and a stub is a failure in
    `implemented` mode: a half-wired implementation cannot pass by refusing.

Run: python -m unittest discover -s core/tests -v
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import contract_suite as suite  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402


# ---------------------------------------------------------------------------
# A bench implementation: in memory, no store, and only as much behaviour as
# the contract names. It exists to show the suite can be passed.
# ---------------------------------------------------------------------------

class BenchStateService:
    def submit(self, request):
        if request.register_revision < 0:
            raise ifc.InterfaceRefused("StateService", "submit", ifc.STALE_REVISION)
        if not request.verb:
            raise ifc.InterfaceRefused("StateService", "submit", ifc.REQUEST_INVALID)
        return ifc.StateAnswer(request.request_id, True,
                               answered_at="2026-12-21T00:00:00",
                               register_revision=request.register_revision)

    def snapshot(self):
        return ifc.Snapshot(1, "2026-12-21T00:00:00", {}, False)


class BenchLeaseStore:
    def __init__(self):
        self.rows = {}

    def acquire(self, kind, scope, owner_id, processes=(), ttl_seconds=0,
                tmp_dir=None):
        if kind not in schema.LEASE_KINDS or not scope:
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.LEASE_INVALID)
        if not owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.ARGUMENT_MISSING)
        if self.held(scope):
            raise ifc.InterfaceRefused("LeaseStore", "acquire", ifc.LEASE_HELD)
        lease = ifc.Lease(lease_id=f"L-{len(self.rows) + 1}", kind=kind, scope=scope,
                          owner_id=owner_id, processes=tuple(processes),
                          tmp_dir=tmp_dir, granted_at="2026-12-21T00:00:00",
                          ends_at="2026-12-21T02:00:00")
        self.rows[lease.lease_id] = lease
        return lease

    def release(self, lease_id, owner_id):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "release", ifc.ARGUMENT_MISSING)
        lease = self.rows.get(lease_id)
        if lease is None or lease.owner_id != owner_id:
            raise ifc.InterfaceRefused("LeaseStore", "release", ifc.LEASE_NOT_HELD)
        return lease

    def held(self, scope=None):
        return [row for row in self.rows.values()
                if (scope is None or row.scope == scope)]

    def reclaim(self, lease_id, live):
        if not lease_id:
            raise ifc.InterfaceRefused("LeaseStore", "reclaim", ifc.ARGUMENT_MISSING)
        lease = self.rows.pop(lease_id, None)
        if lease is None:
            raise ifc.InterfaceRefused("LeaseStore", "reclaim", ifc.LEASE_NOT_HELD)
        return lease


class BenchReceiptStore:
    def __init__(self):
        self.rows = {}

    def issue(self, receipt):
        for name in ifc.Receipt.EVIDENCE_FIELDS:
            if not getattr(receipt, name, ""):
                raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                           ifc.RECEIPT_INCOMPLETE, name)
        if receipt.tree_hash != receipt.observed_tree_hash:
            raise ifc.InterfaceRefused("ReceiptStore", "issue",
                                       ifc.RECEIPT_TREE_MISMATCH)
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
        self.holds = {}
        self._grants = {}

    def revision(self):
        return 1

    def grants(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "grants",
                                       ifc.ARGUMENT_MISSING)
        return list(self._grants.get(scope, []))

    def require_grant(self, scope, at=None):
        if not scope:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.ARGUMENT_MISSING)
        found = self._grants.get(scope, [])
        if not found:
            raise ifc.InterfaceRefused("AuthorityRegister", "require_grant",
                                       ifc.GRANT_MISSING)
        return found[0]

    def place_hold(self, scope, reason, source_id, predicates):
        if not predicates:
            raise ifc.InterfaceRefused("AuthorityRegister", "place_hold",
                                       ifc.HOLD_PREDICATE_REQUIRED)
        for predicate in predicates:
            if predicate.predicate_type not in schema.PREDICATE_TYPES:
                raise ifc.InterfaceRefused("AuthorityRegister", "place_hold",
                                           ifc.PREDICATE_EXPRESSION,
                                           predicate.predicate_type)
        hold = ifc.Hold(hold_id=f"H-{len(self.holds) + 1}", scope=scope,
                        reason=reason, source_id=source_id, state="held",
                        predicates=tuple(predicates))
        self.holds[hold.hold_id] = hold
        return hold

    def evaluate_hold(self, hold_id, facts):
        hold = self.holds.get(hold_id)
        if hold is None:
            raise ifc.InterfaceRefused("AuthorityRegister", "evaluate_hold",
                                       ifc.ARGUMENT_MISSING)
        for predicate in hold.predicates:
            if predicate.predicate_type == "ticket_status":
                actual = (facts.get("ticket_status") or {}).get(predicate.ticket_key)
                if actual != predicate.ticket_state:
                    return hold
            else:
                return hold
        return ifc.Hold(hold.hold_id, hold.scope, hold.reason, hold.source_id,
                        "released", hold.predicates, "2026-12-21T00:00:00", "met")

    def record_definitional(self, ruling):
        if not ruling.candidates:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_definitional",
                                       ifc.MEASUREMENT_UNREGISTERED)
        if not ruling.measurement_script:
            raise ifc.InterfaceRefused("AuthorityRegister", "record_definitional",
                                       ifc.MEASUREMENT_UNREGISTERED)
        return ruling

    def decide_definitional(self, ruling_id, candidate, source_id):
        if not candidate:
            raise ifc.InterfaceRefused("AuthorityRegister", "decide_definitional",
                                       ifc.ARGUMENT_MISSING)
        raise ifc.InterfaceRefused("AuthorityRegister", "decide_definitional",
                                   ifc.ADJUDICATION_OPEN, "the condition is unmet")


class BenchTracker:
    def read_ticket(self, key):
        if not key:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ARGUMENT_MISSING)
        raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                   ifc.ADAPTER_UNKNOWN, "no transport in the bench")

    def list_ready(self, query):
        return []

    def comment(self, key, body, intent_key):
        if not key or not body or not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ARGUMENT_MISSING)
        return ifc.Delivery("written", key=intent_key, remote_id="c-1")

    def transition(self, key, state, source_id, intent_key):
        if not key or not intent_key:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ARGUMENT_MISSING)
        if state not in schema.TICKET_STATES:
            raise ifc.InterfaceRefused("TrackerAdapter", "transition",
                                       ifc.ILLEGAL_TRANSITION, state)
        return ifc.Delivery("written", key=intent_key)

    def validate_delivery(self, key, expected):
        if not key or expected is None:
            raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                       ifc.ARGUMENT_MISSING)
        return expected


class BenchCodeHost:
    def pr_state(self, repo, number):
        if not repo or not number:
            raise ifc.InterfaceRefused("CodeHost", "pr_state", ifc.ARGUMENT_MISSING)
        raise ifc.InterfaceRefused("CodeHost", "pr_state", ifc.ADAPTER_UNKNOWN)

    def runs_for_commit(self, repo, sha):
        if not repo or not sha:
            raise ifc.InterfaceRefused("CodeHost", "runs_for_commit",
                                       ifc.ARGUMENT_MISSING)
        return []

    def merge_state(self, repo, number):
        if not repo or not number:
            raise ifc.InterfaceRefused("CodeHost", "merge_state",
                                       ifc.ARGUMENT_MISSING)
        return {"mergeable": None}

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

    def test_a_permissive_fake_fails_every_interface(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                with self.assertRaises(AssertionError):
                    suite.check_interface(_Inner(), name, permissive_fake(name))

    def test_an_empty_fake_fails(self):
        for name in ifc.STUBS:
            with self.subTest(interface=name):
                with self.assertRaises(AssertionError):
                    suite.check_interface(_Inner(), name, empty_fake(name))

    def test_a_wrong_refusal_code_fails(self):
        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "ReceiptStore",
                                  wrong_code_fake("ReceiptStore"))

    def test_a_half_wired_fake_fails_in_implemented_mode(self):
        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "AuthorityRegister",
                                  half_wired_fake("AuthorityRegister"))

    def test_a_missing_method_fails(self):
        with self.assertRaises(AssertionError):
            suite.check_interface(_Inner(), "CodeHost",
                                  missing_method_fake("CodeHost"))

    def test_an_unknown_expectation_is_refused(self):
        with self.assertRaises(ValueError):
            suite.check_interface(_Inner(), "CodeHost", BENCH["CodeHost"](),
                                  expect="maybe")


class DocumentationDriftTest(unittest.TestCase):
    def test_every_case_code_is_documented_for_its_call(self):
        self.assertEqual(suite.undocumented_cases(), [])

    def test_every_interface_has_cases(self):
        for name in ifc.STUBS:
            self.assertTrue(suite.REFUSAL_CASES.get(name),
                            f"{name} has no documented invalid call")

    def test_an_empty_result_is_declared_per_method(self):
        for pair in suite.EMPTY_OK:
            self.assertIn(pair[0], ifc.INTERFACE_METHODS)
            self.assertIn(pair[1], ifc.INTERFACE_METHODS[pair[0]])

    def test_the_tracker_and_code_host_contract_has_no_scenario(self):
        """S-PLN owns the conformance suite and the fake (TRK-2)."""
        self.assertEqual(suite.SCENARIOS["TrackerAdapter"], ())
        self.assertEqual(suite.SCENARIOS["CodeHost"], ())


if __name__ == "__main__":
    unittest.main()
