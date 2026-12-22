#!/usr/bin/env python3
"""The interfaces frozen at S2-IF: signatures, documented refusals, stubs.

A consumer relies on three things and this suite checks each: the method set is
the documented set, every refusal a caller may meet is a code from one closed
list, and an unimplemented call refuses with `not_implemented` naming the
package that owes it — never a value, never an empty list, never a `False`.

Run: python -m unittest discover -s core/tests -v
"""
import inspect
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402


class DocumentationTest(unittest.TestCase):
    def test_every_interface_is_documented(self):
        self.assertEqual(set(ifc.DOCUMENTED_REFUSALS), set(ifc.STUBS))
        self.assertEqual(set(ifc.STUB_OWNERS), set(ifc.STUBS))

    def test_every_documented_call_exists_on_its_protocol(self):
        protos = {
            "StateService": ifc.StateService,
            "LeaseStore": ifc.LeaseStore,
            "ReceiptStore": ifc.ReceiptStore,
            "AuthorityRegister": ifc.AuthorityRegister,
            "TrackerAdapter": ifc.TrackerAdapter,
            "CodeHost": ifc.CodeHost,
        }
        for name, calls in ifc.DOCUMENTED_REFUSALS.items():
            with self.subTest(interface=name):
                for call in calls:
                    self.assertTrue(hasattr(protos[name], call),
                                    f"{name}.{call} is documented but not declared")

    def test_every_protocol_method_is_documented(self):
        """A method with no documented refusal is a method a caller cannot use."""
        protos = {
            "StateService": ifc.StateService,
            "LeaseStore": ifc.LeaseStore,
            "ReceiptStore": ifc.ReceiptStore,
            "AuthorityRegister": ifc.AuthorityRegister,
            "TrackerAdapter": ifc.TrackerAdapter,
            "CodeHost": ifc.CodeHost,
        }
        for name, proto in protos.items():
            with self.subTest(interface=name):
                declared = {attr for attr in vars(proto) if not attr.startswith("_")}
                self.assertEqual(declared, set(ifc.DOCUMENTED_REFUSALS[name]),
                                 f"{name}: declared and documented differ")

    def test_every_documented_code_is_from_the_closed_list(self):
        for name, calls in ifc.DOCUMENTED_REFUSALS.items():
            for call, codes in calls.items():
                with self.subTest(interface=name, call=call):
                    self.assertTrue(codes, "a call with no refusal code")
                    for code in codes:
                        self.assertIn(code, ifc.CODES)

    def test_not_implemented_is_documented_everywhere(self):
        """Every call may refuse as unimplemented, and says so in its list."""
        for name, calls in ifc.DOCUMENTED_REFUSALS.items():
            for call, codes in calls.items():
                self.assertIn(ifc.NOT_IMPLEMENTED, codes,
                              f"{name}.{call} does not admit not_implemented")

    def test_the_stub_owners_are_packages_of_this_build(self):
        known = {"P01", "P02", "P04", "P05", "P07", "P09", "P11", "P12",
                 "S-PLN", "S5", "S7a", "S9"}
        for name, owner in ifc.STUB_OWNERS.items():
            with self.subTest(interface=name):
                self.assertIn(owner, known)

    def test_a_code_outside_the_list_cannot_be_raised(self):
        with self.assertRaises(ValueError):
            ifc.InterfaceRefused("StateService", "submit", "made_up_code")


class StubRefusalTest(unittest.TestCase):
    """An unimplemented call refuses loudly and returns nothing, ever."""

    def calls(self):
        yield "StateService", "submit", (object(),), {}
        yield "StateService", "snapshot", (), {}
        yield "LeaseStore", "acquire", (), {}
        yield "LeaseStore", "release", (), {}
        yield "LeaseStore", "held", (), {}
        yield "LeaseStore", "reclaim", (), {}
        yield "ReceiptStore", "issue", (), {}
        yield "ReceiptStore", "read", (), {}
        yield "ReceiptStore", "validate", (), {}
        yield "AuthorityRegister", "revision", (), {}
        yield "AuthorityRegister", "grants", (), {}
        yield "AuthorityRegister", "require_grant", (), {}
        yield "AuthorityRegister", "place_hold", (), {}
        yield "AuthorityRegister", "evaluate_hold", (), {}
        yield "AuthorityRegister", "record_definitional", (), {}
        yield "AuthorityRegister", "decide_definitional", (), {}
        yield "TrackerAdapter", "read_ticket", (), {}
        yield "TrackerAdapter", "list_ready", (), {}
        yield "TrackerAdapter", "comment", (), {}
        yield "TrackerAdapter", "transition", (), {}
        yield "TrackerAdapter", "validate_delivery", (), {}
        yield "CodeHost", "pr_state", (), {}
        yield "CodeHost", "runs_for_commit", (), {}
        yield "CodeHost", "merge_state", (), {}
        yield "CodeHost", "validate_delivery", (), {}

    def test_every_call_of_every_stub_refuses_with_the_typed_code(self):
        for interface, call, args, kwargs in self.calls():
            with self.subTest(interface=interface, call=call):
                impl = ifc.stub(interface)
                with self.assertRaises(ifc.NotImplementedRefusal) as caught:
                    getattr(impl, call)(*args, **kwargs)
                refusal = caught.exception
                self.assertEqual(refusal.code, ifc.NOT_IMPLEMENTED)
                self.assertEqual(refusal.interface, interface)
                self.assertEqual(refusal.call, call)
                self.assertEqual(refusal.owner, ifc.STUB_OWNERS[interface])

    def test_a_stub_never_returns_a_value(self):
        """The one failure a stub must not have: answering with nothing."""
        for interface, call, args, kwargs in self.calls():
            with self.subTest(interface=interface, call=call):
                impl = ifc.stub(interface)
                try:
                    value = getattr(impl, call)(*args, **kwargs)
                except ifc.InterfaceRefused:
                    continue
                self.fail(f"{interface}.{call} returned {value!r} instead of refusing")

    def test_the_refusal_is_a_runtime_error_with_a_readable_message(self):
        with self.assertRaises(ifc.NotImplementedRefusal) as caught:
            ifc.stub("LeaseStore").held()
        self.assertIn("LeaseStore.held", str(caught.exception))
        self.assertIn(ifc.STUB_OWNERS["LeaseStore"], str(caught.exception))


class VerbSignatureTest(unittest.TestCase):
    def test_init_reconcile_and_next_refuse_until_their_owner_lands(self):
        cases = (
            ("init", lambda: ifc.init({}, state_root="C:/tmp/x"), "P01"),
            ("reconcile", lambda: ifc.reconcile({}, register_revision=1), "P02"),
            ("next", lambda: ifc.next(ifc.Snapshot(1, "t", {}, False),
                                      register_revision=1), "S9"),
        )
        for name, call, owner in cases:
            with self.subTest(verb=name):
                with self.assertRaises(ifc.NotImplementedRefusal) as caught:
                    call()
                self.assertEqual(caught.exception.owner, owner)
                self.assertEqual(caught.exception.code, ifc.NOT_IMPLEMENTED)

    def test_the_verbs_are_keyword_only_where_the_plan_says(self):
        init_sig = inspect.signature(ifc.init)
        self.assertIn("state_root", init_sig.parameters)
        self.assertEqual(init_sig.parameters["state_root"].kind,
                         inspect.Parameter.KEYWORD_ONLY)
        for name in ("reconcile", "next"):
            sig = inspect.signature(getattr(ifc, name))
            self.assertIn("register_revision", sig.parameters)
            self.assertEqual(sig.parameters["register_revision"].kind,
                             inspect.Parameter.KEYWORD_ONLY)

    def test_render_next_names_the_action_and_its_ticket(self):
        text = ifc.render_next(ifc.NextAction("dispatch", "PROJ-1", "ready"))
        self.assertIn("dispatch", text)
        self.assertIn("PROJ-1", text)
        with self.assertRaises(ifc.InterfaceRefused):
            ifc.render_next(None)

    def test_a_next_action_is_one_action(self):
        """OPS-1: `next` names exactly one legal action, so the shape is scalar."""
        import dataclasses
        names = [f.name for f in dataclasses.fields(ifc.NextAction)]
        self.assertEqual(names, ["action", "ticket_key", "reason"])
        self.assertIsInstance(ifc.NextAction("dispatch").action, str)


class DataPolicyFieldTest(unittest.TestCase):
    """CFG-1: one field, validated by the engine S1b already wired."""

    def test_the_field_name_is_the_one_cfg_1_names(self):
        self.assertEqual(ifc.DATA_POLICY_FIELD, "data_policy")
        self.assertEqual(ifc.DATA_POLICY_REQUIRED, ("scan", "fail_closed"))

    def test_a_missing_field_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            ifc.validate_data_policy(None)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)

    def test_a_field_without_a_scan_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused):
            ifc.validate_data_policy({"fail_closed": True})

    def test_an_unwired_scan_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            ifc.validate_data_policy({"scan": "no-such-engine",
                                      "fail_closed": True})
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("unwired", str(caught.exception).lower()
                      + str(caught.exception.detail).lower())

    def test_a_valid_policy_passes_through_the_one_engine(self):
        normalized = ifc.validate_data_policy({"scan": "secret-engine/v1",
                                               "fail_closed": True})
        self.assertTrue(normalized["fail_closed"])
        self.assertIn("pattern_sets", normalized)


class VocabularyBindingTest(unittest.TestCase):
    def test_an_adapter_speaks_the_ledger_ticket_vocabulary(self):
        self.assertEqual(ifc.TICKET_STATES, schema.TICKET_STATES)

    def test_the_lease_kinds_are_from_the_schema(self):
        for kind in schema.LEASE_KINDS:
            self.assertIn(kind, schema.LEASE_KINDS)
        self.assertEqual(set(schema.LEASE_KINDS), {"suite", "ab", "session"})

    def test_a_process_identity_is_a_pid_plus_a_creation_time(self):
        import dataclasses
        names = [f.name for f in dataclasses.fields(ifc.ProcessIdentity)]
        self.assertEqual(names, ["pid", "created_at"])

    def test_an_unknown_creation_time_never_matches(self):
        one = ifc.ProcessIdentity(pid=4, created_at=None)
        two = ifc.ProcessIdentity(pid=4, created_at=None)
        self.assertFalse(one.same_process(two))
        self.assertFalse(one.same_process(None))

    def test_a_reused_pid_is_another_process(self):
        one = ifc.ProcessIdentity(pid=4, created_at="100")
        two = ifc.ProcessIdentity(pid=4, created_at="200")
        self.assertFalse(one.same_process(two))
        self.assertTrue(one.same_process(ifc.ProcessIdentity(pid=4, created_at="100")))

    def test_the_current_process_has_an_identity(self):
        me = ifc.ProcessIdentity.current()
        self.assertEqual(me.pid, __import__("os").getpid())
        if __import__("os").name == "nt":
            self.assertIsNotNone(me.created_at)
            self.assertEqual(me.created_at,
                             ifc.process_creation_time(me.pid),
                             "the creation time is not stable across reads")

    def test_a_receipt_declares_its_evidence_fields(self):
        for name in ("assignment_id", "provider_id", "input_hash", "artifact_hash",
                     "tree_hash", "terminal_status", "verified_tree"):
            self.assertIn(name, ifc.Receipt.EVIDENCE_FIELDS)


if __name__ == "__main__":
    unittest.main()
