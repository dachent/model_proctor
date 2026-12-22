#!/usr/bin/env python3
"""The refusal lists against the code that raises them (S2-IF-5 item 3).

A list that drifts from its module is worse than no list: a consumer switches
on a code and meets one it was never told about. This test reads the merged
modules and fails when a call raises a code its documented list does not name.

What is checked, and its limit: a literal call name — `_refuse("record_grant",
ifc.GRANT_CONSUMED)` or `InterfaceRefused(INTERFACE, "consume_grant", ...)` —
must be a call of the frozen interface whose list names that code. A refusal
that takes the call name from a parameter (`_store_refusal(call, error)`) is
reachable from every call, which is why `LOCK_HELD` and `SCHEMA_REFUSED` are
named on every call of every store; the test asserts that too. A module verb
outside the protocol (the StateService file layer: `read_request`,
`write_answer`; the register's import helpers; the write pipeline's `begin` and
`settle`) is checked against the closed `CODES` vocabulary only: those calls
are not in the frozen per-call lists, so a code they raise cannot be checked
against a list that does not name them.
"""
import ast
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(_HERE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import interfaces as ifc  # noqa: E402

STORE_CODES = (ifc.LOCK_HELD, ifc.SCHEMA_REFUSED)
# A code raised only by a lost race, which a single-threaded caller and the
# contract suite cannot provoke: `evaluate_hold` releases the hold with
# `WHERE state='held'`, and a zero rowcount means another writer got there first
# between its read and its write. The listing stays out of the per-call lists
# for that reason: the suite would owe a case it cannot write. Any *other*
# literal call raising an unlisted code fails below.
LOST_RACE = {
    ("grant_register.py", "evaluate_hold", ifc.ILLEGAL_TRANSITION):
        "another writer released the hold between the read and the write",
}
MODULES = {
    "grant_register.py": "AuthorityRegister",
    "ledger.py": "Ledger",
    "lease_store.py": "LeaseStore",
    "state_service.py": "StateService",
    "receipt_store.py": "ReceiptStore",
}


def _literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _code(node):
    """`ifc.CODE` as the code text, or None."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id == "ifc":
            return getattr(ifc, node.attr, None)
    return None


def raised(path):
    """[(call, code)] every refusal in `path` with a literal call name."""
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        args = node.args
        if name == "_refuse" and len(args) >= 2:
            out.append((_literal(args[0]), _code(args[1])))
        elif name == "InterfaceRefused" and len(args) >= 3:
            out.append((_literal(args[1]), _code(args[2])))
        elif name == "NotImplementedRefusal" and len(args) >= 2:
            out.append((_literal(args[1]), ifc.NOT_IMPLEMENTED))
    return [(call, code) for call, code in out if call and code]


class RefusalListsTest(unittest.TestCase):

    def test_a_store_code_is_named_on_every_call(self):
        # `connection` only hands out the handle; it runs no statement, so the
        # store's codes are not its own.
        getters = {("Ledger", "connection")}
        for interface in ("AuthorityRegister", "Ledger", "LeaseStore",
                          "ReceiptStore", "StateService"):
            for call, codes in ifc.DOCUMENTED_REFUSALS[interface].items():
                if (interface, call) in getters:
                    continue
                for code in STORE_CODES:
                    with self.subTest(interface=interface, call=call, code=code):
                        self.assertIn(code, codes,
                                      f"{interface}.{call} can meet {code} and "
                                      f"its list does not name it")
                        self.assertIn(code,
                                      ifc.IMPLICIT_REFUSALS[interface])

    def test_the_two_reserved_codes_exist(self):
        for code in (ifc.CAP_EXCEEDED, ifc.RECEIPT_EXISTS):
            self.assertIn(code, ifc.CODES)
        self.assertIn(ifc.RECEIPT_EXISTS,
                      ifc.DOCUMENTED_REFUSALS["ReceiptStore"]["issue"])
        self.assertIn("CAP_EXCEEDED",
                      ifc.LeaseStore.acquire_slot.__doc__ or "",
                      "acquire_slot's docstring names the cap refusal")

    def test_every_literal_call_names_its_documented_codes(self):
        seen = 0
        for name, interface in MODULES.items():
            path = os.path.join(_CORE, name)
            if not os.path.exists(path):
                continue
            documented = ifc.DOCUMENTED_REFUSALS[interface]
            implicit = ifc.IMPLICIT_REFUSALS.get(interface, ())
            for call, code in raised(path):
                if call not in documented:
                    # a module verb, outside the frozen per-call lists
                    with self.subTest(module=name, call=call, code=code):
                        self.assertIn(code, ifc.CODES,
                                      f"{name} raises an unknown code {code!r}")
                    continue
                seen += 1
                with self.subTest(module=name, call=call, code=code):
                    if (name, call, code) in LOST_RACE:
                        continue
                    self.assertIn(code, documented[call] + tuple(implicit) + (
                        ifc.NOT_IMPLEMENTED,), f"{name}: {call} raises {code} "
                                               f"and its list does not name it")
        self.assertGreater(seen, 40, "the parse found almost no literal refusals")


if __name__ == "__main__":
    unittest.main()
