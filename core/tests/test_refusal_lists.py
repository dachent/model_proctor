#!/usr/bin/env python3
"""The refusal lists against the code that raises them (S2-IF-5 item 3, round 2).

Three checks, because none of them sees everything on its own:

1. the store-level codes (`LOCK_HELD`, `SCHEMA_REFUSED`, and the code a closed
   store gives — `argument_missing` for the register, `lease_invalid` for the
   lease store) are named on every call of the store interfaces and in
   `IMPLICIT_REFUSALS`, so no per-call case is owed;
2. a literal refusal in a merged module — `_refuse("record_grant", ifc.X)`,
   `InterfaceRefused(IFACE, "x", ...)`, with a local `call = "x"` or a local
   code resolved — must name a code its call's list names;
3. a table of calls that `ast` cannot follow (a helper takes `call`, a code is
   passed up from another store) is **run on the real stores**, and for every
   call the table covers the codes it provokes must equal what the list names,
   minus the implicit ones. That direction is what turns a deleted list entry
   red: the real store still raises, the list no longer names it.

`core/state_service.py` has no `submit` or `snapshot` (the file layer is P01's
and its interface methods land with it), so nothing there is checked: this file
does not make StateService look covered.
"""
import ast
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.dirname(_HERE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import contract_suite  # noqa: E402
import grant_register  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import receipt_store  # noqa: E402

NOW = "2026-12-21T00:00:00"
STORE_CODES = (ifc.LOCK_HELD, ifc.SCHEMA_REFUSED)
CLOSED = {"AuthorityRegister": ifc.ARGUMENT_MISSING, "LeaseStore": ifc.LEASE_INVALID}
# A code raised only by a lost race: `evaluate_hold` releases with
# `WHERE state='held'` and a zero rowcount means another writer got there first.
LOST_RACE = {("grant_register.py", "evaluate_hold", ifc.ILLEGAL_TRANSITION):
                 "another writer released the hold between the read and the "
                 "write",
             ("grant_register.py", "decide_definitional", ifc.ILLEGAL_TRANSITION):
                 "another writer closed the ruling between the read and the "
                 "write"}
MODULES = {"grant_register.py": "AuthorityRegister", "ledger.py": "Ledger",
           "lease_store.py": "LeaseStore", "state_service.py": "StateService",
           "receipt_store.py": "ReceiptStore"}


def _literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(
        node.value, str) else None


def _code(node):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id == "ifc":
            return getattr(ifc, node.attr, None)
    return None


def _own(scope):
    """Every node of one scope, without descending into a nested function."""
    out = []
    stack = list(scope.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        out.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return out


def _constants(scope):
    """`call = "x"` and `code = ifc.Y` of one scope only."""
    out = {}
    for node in _own(scope):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            value = _literal(node.value) or _code(node.value)
            if value:
                out[node.targets[0].id] = value
    return out


def raised(path):
    """[(call, code)] every refusal in `path`, literals and per-function locals."""
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    out = []
    scopes = [tree] + [node for node in ast.walk(tree)
                       if isinstance(node, ast.FunctionDef)]
    for scope in scopes:
        out.extend(_raised_in(scope, _constants(scope)))
    return [(call, code) for call, code in out if call and code]


def _raised_in(scope, local):

    def text(node):
        if isinstance(node, ast.Name):
            return local.get(node.id)
        return _literal(node)

    def number(node):
        if isinstance(node, ast.Name):
            return local.get(node.id)
        return _code(node)

    out = []
    for node in _own(scope):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        args = node.args
        if name == "_refuse" and len(args) >= 2:
            out.append((text(args[0]), number(args[1])))
        elif name == "InterfaceRefused" and len(args) >= 3:
            out.append((text(args[1]), number(args[2])))
        elif name == "NotImplementedRefusal" and len(args) >= 2:
            out.append((text(args[1]), ifc.NOT_IMPLEMENTED))
    return [(call, code) for call, code in out if call and code]


def _stores():
    """A fresh real register and receipt store on one seeded in-memory store."""
    conn = contract_suite.memory_connection()
    contract_suite.seed(conn)
    store = ledger.Ledger(conn=conn)
    return (grant_register.AuthorityRegister(store),
            receipt_store.ReceiptStore(store))


def _ruling(**k):
    values = {"ruling_id": "RU-TX", "kind": "directive", "text": "t",
              "text_hash": "h", "source_id": "github:comment:1",
              "author_kind": "owner", "created_at": NOW}
    values.update(k)
    return ifc.Ruling(**values)


def _hold_predicate():
    return (ifc.HoldPredicate("at_green", at_id="AT-1"),)


def _grant(r, scope, grant_id, source):
    return r.record_grant(ifc.Grant(grant_id, scope, "active", source,
                                    "owner_comment"))


def _clash_event(register):
    """An event id another entity already holds, for the duplicate path."""
    conn = register.connection()
    if not conn.execute("SELECT 1 FROM events WHERE id=?",
                        (contract_suite.CLASH_EVENT,)).fetchone():
        conn.execute("INSERT INTO events(id, seq, at, kind, entity_type, "
                     "entity_id, state_to, revision_before, revision_after) "
                     "VALUES(?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM events), "
                     "'t', 'state', 'ruling', 'R-CLASH', 'OPEN', 0, 1)",
                     (contract_suite.CLASH_EVENT,))
    return contract_suite.CLASH_EVENT


def _closed_ruling(r):
    """A ruling whose condition is met, measured and decided: CLOSED."""
    r.record_definitional(ifc.DefinitionalRuling(
        "D-TX", "q", "the rule", candidates=("a", "b"),
        measurement_script="scripts/measure.py", measurement_script_sha256="abc",
        measurement_script_commit="0" * 40))
    r.record_condition_met("D-TX", NOW, "it landed")
    r.record_measurement(contract_suite._measurement(
        measurement_id="M-TX", definitional_id="D-TX"))
    return r.decide_definitional("D-TX", "a", "github:comment:1")


def _refused(code, action, *args, **kwargs):
    """Run `action` and give the code it raised; assert it refused."""
    try:
        action(*args, **kwargs)
    except ifc.InterfaceRefused as exc:
        if exc.code != code:
            raise AssertionError(f"refused as {exc.code}, expected {code}: "
                                 f"{exc.detail}") from None
        return exc
    raise AssertionError(f"{action} returned instead of refusing {code}")


# (interface, call, code, run(r, rs)) — the calls `ast` cannot follow.
TABLE = [
    ("AuthorityRegister", "record_ruling", ifc.TRANSCRIPT_NOT_APPROVAL,
     lambda r, rs: _refused(ifc.TRANSCRIPT_NOT_APPROVAL, r.record_ruling,
                            _ruling(source_id="prompt:1"))),
    ("AuthorityRegister", "record_ruling", ifc.DUPLICATE_EVENT,
     lambda r, rs: (r.record_ruling(_ruling()),
                    _refused(ifc.DUPLICATE_EVENT, r.record_ruling,
                             _ruling(text="other", text_hash="h2")))),
    ("AuthorityRegister", "record_grant", ifc.GRANT_RELAY_ACTIVE,
     lambda r, rs: _refused(ifc.GRANT_RELAY_ACTIVE, r.record_grant,
                            ifc.Grant("G-TX", "s", "active", "github:comment:2",
                                      "relay"))),
    ("AuthorityRegister", "record_grant", ifc.TRANSCRIPT_NOT_APPROVAL,
     lambda r, rs: _refused(ifc.TRANSCRIPT_NOT_APPROVAL, r.record_grant,
                            ifc.Grant("G-TX", "s", "active", "transcript:1",
                                      "user_message"))),
    ("AuthorityRegister", "record_grant", ifc.GRANT_CONSUMED,
     lambda r, rs: (_grant(r, "spent", "G-S", "github:comment:3"),
                    r.consume_grant("G-S", "act", "EV-TX"),
                    _refused(ifc.GRANT_CONSUMED, _grant, r, "spent", "G-S2",
                             "github:comment:3"))),
    ("AuthorityRegister", "record_grant", ifc.DUPLICATE_EVENT,
     lambda r, rs: (_grant(r, "twin", "G-A", "github:comment:4"),
                    _refused(ifc.DUPLICATE_EVENT, _grant, r, "TWIN", "G-B",
                             "github:comment:5"))),
    ("AuthorityRegister", "place_hold", ifc.HOLD_PREDICATE_REQUIRED,
     lambda r, rs: _refused(ifc.HOLD_PREDICATE_REQUIRED, r.place_hold, "h",
                            "why", "github:comment:6", ())),
    ("AuthorityRegister", "place_hold", ifc.PREDICATE_EXPRESSION,
     lambda r, rs: _refused(ifc.PREDICATE_EXPRESSION, r.place_hold, "h", "why",
                            "github:comment:6",
                            (ifc.HoldPredicate(predicate_type="expression"),))),
    ("AuthorityRegister", "place_hold", ifc.TRANSCRIPT_NOT_APPROVAL,
     lambda r, rs: _refused(ifc.TRANSCRIPT_NOT_APPROVAL, r.place_hold, "h",
                            "why", "prompt:1", _hold_predicate())),
    ("AuthorityRegister", "place_hold", ifc.GRANT_RELAY_ACTIVE,
     lambda r, rs: (r.record_ruling(_ruling(ruling_id="RU-RL",
                                            author_kind="relay",
                                            source_id="github:comment:7")),
                    _refused(ifc.GRANT_RELAY_ACTIVE, r.place_hold, "h", "why",
                             "github:comment:7", _hold_predicate()))),
    ("AuthorityRegister", "place_hold", ifc.DUPLICATE_EVENT,
     lambda r, rs: (r.place_hold("twin", "why", "github:comment:8",
                                 _hold_predicate()),
                    _refused(ifc.DUPLICATE_EVENT, r.place_hold, "TWIN", "why",
                             "github:comment:9", _hold_predicate()))),
    ("AuthorityRegister", "release_hold", ifc.GRANT_RELAY_ACTIVE,
     lambda r, rs: (r.record_ruling(_ruling(ruling_id="RU-RL",
                                            author_kind="relay",
                                            source_id="github:comment:7")),
                    _refused(ifc.GRANT_RELAY_ACTIVE, r.release_hold,
                             r.place_hold("h", "why", "github:comment:11",
                                          _hold_predicate()).hold_id,
                             "why", "github:comment:7"))),
    ("AuthorityRegister", "release_hold", ifc.TRANSCRIPT_NOT_APPROVAL,
     lambda r, rs: _refused(
         ifc.TRANSCRIPT_NOT_APPROVAL, r.release_hold,
         r.place_hold("h", "why", "github:comment:12",
                      _hold_predicate()).hold_id, "why", "prompt:1")),
    ("AuthorityRegister", "consume_grant", ifc.GRANT_CONSUMED,
     lambda r, rs: (_grant(r, "once", "G-O", "github:comment:13"),
                    r.consume_grant("G-O", "a", "EV-1"),
                    _refused(ifc.GRANT_CONSUMED, r.consume_grant, "G-O", "b",
                             "EV-2"))),
    ("AuthorityRegister", "consume_grant", ifc.GRANT_MISSING,
     lambda r, rs: _refused(ifc.GRANT_MISSING, r.consume_grant, "no-grant",
                            "a", "EV-TX")),
    ("AuthorityRegister", "consume_grant", ifc.GRANT_EXPIRED,
     lambda r, rs: (r.record_grant(ifc.Grant(
         "G-E", "exp", "active", "github:comment:14", "owner_comment",
         expires_at="2020-01-01T00:00:00")),
         _refused(ifc.GRANT_EXPIRED, r.consume_grant, "G-E", "a", "EV-TX"))),
    ("AuthorityRegister", "consume_grant", ifc.DUPLICATE_EVENT,
     lambda r, rs: (_grant(r, "dup-ev", "G-D", "github:comment:15"),
                    _clash_event(r),
                    _refused(ifc.DUPLICATE_EVENT, r.consume_grant, "G-D", "a",
                             contract_suite.CLASH_EVENT))),
    ("AuthorityRegister", "record_definitional", ifc.MEASUREMENT_UNREGISTERED,
     lambda r, rs: _refused(ifc.MEASUREMENT_UNREGISTERED, r.record_definitional,
                            ifc.DefinitionalRuling("D-N", "q", "r",
                                                   candidates=("a",)))),
    ("AuthorityRegister", "record_definitional", ifc.DUPLICATE_EVENT,
     lambda r, rs: (r.record_definitional(ifc.DefinitionalRuling(
         "D-DUP", "q", "the rule", candidates=("a", "b"),
         measurement_script="s.py", measurement_script_sha256="abc",
         measurement_script_commit="0" * 40)),
         _refused(ifc.DUPLICATE_EVENT, r.record_definitional,
                  ifc.DefinitionalRuling(
                      "D-DUP", "q", "other words", candidates=("a", "b"),
                      measurement_script="s.py", measurement_script_sha256="abc",
                      measurement_script_commit="0" * 40)))),
    ("AuthorityRegister", "record_measurement", ifc.MEASUREMENT_REFUSED,
     lambda r, rs: _refused(ifc.MEASUREMENT_REFUSED, r.record_measurement,
                            contract_suite._measurement(measurement_id="M-N",
                                                        ended_at=None))),
    ("AuthorityRegister", "record_measurement",
     ifc.MEASUREMENT_NOT_DISCRIMINATING,
     lambda r, rs: _refused(ifc.MEASUREMENT_NOT_DISCRIMINATING,
                            r.record_measurement,
                            contract_suite._measurement(
                                measurement_id="M-EQ",
                                results={"a": 1, "b": 1}))),
    ("AuthorityRegister", "record_measurement", ifc.DUPLICATE_EVENT,
     lambda r, rs: (r.record_measurement(contract_suite._measurement(
         measurement_id="M-D")),
         _refused(ifc.DUPLICATE_EVENT, r.record_measurement,
                  contract_suite._measurement(measurement_id="M-D")))),
    ("AuthorityRegister", "record_condition_met", ifc.ADJUDICATION_OPEN,
     lambda r, rs: (_closed_ruling(r),
                    _refused(ifc.ADJUDICATION_OPEN, r.record_condition_met,
                             "D-TX", NOW, "again"))),
    ("AuthorityRegister", "decide_definitional", ifc.ADJUDICATION_OPEN,
     lambda r, rs: _refused(ifc.ADJUDICATION_OPEN, r.decide_definitional,
                            "D-2", "a", "github:comment:16")),
    ("AuthorityRegister", "decide_definitional",
     ifc.MEASUREMENT_NOT_DISCRIMINATING,
     lambda r, rs: (r.record_definitional(ifc.DefinitionalRuling(
         "D-NM", "q", "r", candidates=("a", "b"),
         measurement_script="scripts/measure.py",
         measurement_script_sha256="abc", measurement_script_commit="0" * 40)),
         r.record_condition_met("D-NM", NOW, "it landed"),
         _refused(ifc.MEASUREMENT_NOT_DISCRIMINATING, r.decide_definitional,
                  "D-NM", "a", "github:comment:17"))),
    ("ReceiptStore", "issue", ifc.RECEIPT_INCOMPLETE,
     lambda r, rs: _refused(ifc.RECEIPT_INCOMPLETE, rs.issue,
                            contract_suite._receipt(artifact_hash=""))),
    ("ReceiptStore", "issue", ifc.RECEIPT_TREE_MISMATCH,
     lambda r, rs: _refused(ifc.RECEIPT_TREE_MISMATCH, rs.issue,
                            contract_suite._receipt(tree_hash="a",
                                                    observed_tree_hash="b"))),
    ("ReceiptStore", "issue", ifc.RECEIPT_SPOOL_SUPPLIED,
     lambda r, rs: _refused(ifc.RECEIPT_SPOOL_SUPPLIED, rs.issue,
                            contract_suite._receipt(origin="spool"))),
    ("ReceiptStore", "issue", ifc.RECEIPT_ORIGIN_UNKNOWN,
     lambda r, rs: _refused(ifc.RECEIPT_ORIGIN_UNKNOWN, rs.issue,
                            contract_suite._receipt(origin="somewhere"))),
    ("ReceiptStore", "issue", ifc.RECEIPT_EXISTS,
     lambda r, rs: (rs.issue(contract_suite._receipt(receipt_id="R-TX")),
                    _refused(ifc.RECEIPT_EXISTS, rs.issue,
                             contract_suite._receipt(receipt_id="R-TX")))),
    ("ReceiptStore", "issue", ifc.DUPLICATE_EVENT,
     lambda r, rs: (_clash_event(r),
                    _refused(ifc.DUPLICATE_EVENT, rs.issue,
                             contract_suite._receipt(receipt_id="R-CLASH")))),
]


class RefusalListsTest(unittest.TestCase):

    def test_a_store_code_is_named_on_every_call(self):
        getters = {("Ledger", "connection")}      # it runs no statement
        for interface in ("AuthorityRegister", "Ledger", "LeaseStore",
                          "ReceiptStore", "StateService"):
            codes = STORE_CODES + ((CLOSED[interface],) if interface in CLOSED
                                   else ())
            for call, listed in ifc.DOCUMENTED_REFUSALS[interface].items():
                if (interface, call) in getters:
                    continue
                for code in codes:
                    with self.subTest(interface=interface, call=call, code=code):
                        self.assertIn(code, listed)
                        self.assertIn(code,
                                      ifc.IMPLICIT_REFUSALS[interface])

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
                    with self.subTest(module=name, call=call, code=code):
                        self.assertIn(code, ifc.CODES)
                    continue
                seen += 1
                if (name, call, code) in LOST_RACE:
                    continue
                with self.subTest(module=name, call=call, code=code):
                    self.assertIn(code, documented[call] + tuple(implicit)
                                  + (ifc.NOT_IMPLEMENTED,))
        self.assertGreater(seen, 50, "the parse found almost no literal refusals")

    def test_the_table_runs_on_the_real_stores(self):
        for interface, call, code, run in TABLE:
            with self.subTest(interface=interface, call=call, code=code):
                register, receipts = _stores()
                run(register, receipts)
                self.assertIn(code, ifc.DOCUMENTED_REFUSALS[interface][call]
                              + tuple(ifc.IMPLICIT_REFUSALS.get(interface, ())),
                              f"the real store raises {code} and the list "
                              f"does not name it")

    def test_a_code_with_two_causes_says_which(self):
        """TRANSCRIPT_NOT_APPROVAL and ARGUMENT_MISSING have more than one cause:
        the detail has to say which rule refused, or the test above passes for
        the wrong reason."""
        register, _receipts = _stores()
        form = _refused(ifc.TRANSCRIPT_NOT_APPROVAL, register.record_grant,
                        ifc.Grant("G-F", "s", "active", "prompt:1",
                                  "user_message"))
        self.assertIn("prompt form", str(form.detail))
        register.record_ruling(_ruling(ruling_id="RU-H", author_kind="harness",
                                       source_id="github:comment:31"))
        ruled = _refused(ifc.TRANSCRIPT_NOT_APPROVAL, register.record_grant,
                         ifc.Grant("G-H", "s2", "active", "github:comment:31",
                                   "owner_comment"))
        self.assertIn("harness-authored", str(ruled.detail))
        scope = _refused(ifc.ARGUMENT_MISSING, register.record_grant,
                         ifc.Grant("G-S", " s", "active", "github:comment:32",
                                   "owner_comment"))
        self.assertIn("blank", str(scope.detail))
        source = _refused(ifc.ARGUMENT_MISSING, register.record_grant,
                          ifc.Grant("G-S2", "s3", "active", "not:a:source",
                                    "owner_comment"))
        self.assertIn("not a source id", str(source.detail))

    def test_every_listed_code_of_a_covered_call_is_in_the_table(self):
        covered = {}
        for interface, call, code, _run in TABLE:
            covered.setdefault((interface, call), set()).add(code)
        for (interface, call), provoked in covered.items():
            listed = set(ifc.DOCUMENTED_REFUSALS[interface][call])
            implicit = set(ifc.IMPLICIT_REFUSALS.get(interface, ()))
            lost = {code for (module, c, code), _why in LOST_RACE.items()
                    if c == call and MODULES.get(module) == interface}
            want = listed - implicit - {ifc.NOT_IMPLEMENTED} - lost
            with self.subTest(interface=interface, call=call):
                self.assertEqual(provoked - implicit, want,
                                 f"{interface}.{call}: the table provokes "
                                 f"{sorted(provoked - implicit)} and the list "
                                 f"names {sorted(want)}")


if __name__ == "__main__":
    unittest.main()
