#!/usr/bin/env python3
"""Every refusal a module can raise is named by a row of that module, and back.

The walk: each core module (not `interfaces.py`, not `contract_suite.py`) is
parsed with `ast`. A refusal code is

  * an `ifc.NAME` whose NAME is one of the names listed in `interfaces.CODES`
    (so only codes of the closed list, and resolved through `interfaces.py`), or
  * the string literal in the code position of a refusal constructor —
    `InterfaceRefused(interface, call, code, ...)` (index 2) or any other
    `*Refused`/`*Unreadable` (index 0).

An occurrence inside a comparison (`==`, `in`, `not in`) or inside a module-level
ALL-CAPS tuple/list (a catalogue) is not a raise and does not count.

**What the walk cannot see:** a code built at run time (an f-string, a value from
a table read at run time when the table is not a literal in the file), a code
passed through a variable that never carries the `ifc.` prefix and is not a
constructor argument, a code raised by a module the walk does not parse
(`interfaces.py`, `contract_suite.py`, the test doubles), and a code that is only
reachable through a helper in another module. A code listed here as UNREACHABLE
is one the walk sees but a test cannot drive; the test asserts it is still
unnamed by any test, so the entry must go when one names it.
"""
import ast
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "core"
SKIP = {"interfaces.py", "contract_suite.py"}

# Codes the walk sees and no test can drive, with the reason. Each entry is
# checked: a test that names the code turns this file red until the row exists.
# Codes a test could drive but none does: no row is written for them (a row
# names a test), so they are listed here and in the report. Each entry is
# checked the other way: when a test names the code, this file goes red and the
# row is owed.
UNTESTED = {
    ("core/backup.py", "backup_failed"):
        "no test in #167 names it; the take path returns a failed result instead "
        "of raising here in every case a fixture can build",
    ("core/backup.py", "duplicate_event"):
        "no test in #167 names it",
    ("core/backup.py", "rebuild_failed"):
        "no test in #167 names it",
    ("core/backup.py", "record_missing"):
        "no test in #167 names it",
    ("core/backup.py", "record_unreadable"):
        "no test in #167 names it",
    ("core/backup.py", "schema_incomplete"):
        "no test in #167 names it",
    ("core/backup.py", "store_missing"):
        "no test in #167 names it",
    ("core/backup.py", "upgrade_required"):
        "no test in #167 names it",
    ("core/definitional.py", "illegal_transition"):
        "no test in #169 names it",
    ("core/definitional.py", "lease_invalid"):
        "no test in #169 names it",
    ("core/resume.py", "argument_missing"):
        "no test in #168 names it",
    ("core/session_import.py", "argument_missing"):
        "no test in #168 names it",
    ("core/session_import.py", "request_invalid"):
        "no test in #168 names it",
    ("core/state_commands.py", "adapter_unknown"):
        "no test in #168 names it",
    ("core/state_commands.py", "incidents_unmigrated"):
        "no test in #168 names it",
}


UNREACHABLE = {
    ("core/state_schema.py", "migration_incomplete"):
        "guards a migration that half-applies; `apply_migrations` writes the "
        "version marker with its statements, so no fixture can leave it behind",
}


def parse(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def interfaces_module():
    return parse(CORE / "interfaces.py")


def code_names_and_values():
    tree = interfaces_module()
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and \
                    isinstance(node.value, ast.Constant) and \
                    isinstance(node.value.value, str):
                values[target.id] = node.value.value
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id == "CODES":
                names = {e.id for e in node.value.elts if isinstance(e, ast.Name)}
    return names, values


def catalogues(tree):
    out = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id.isupper() and \
                    isinstance(node.value, (ast.Tuple, ast.List, ast.Set)):
                out.add(target.id)
    return out


def not_a_raise(tree):
    cat = catalogues(tree)
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) or isinstance(node, (ast.In, ast.NotIn)):
            for inner in ast.walk(node):
                skip.add(id(inner))
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in cat:
                    for inner in ast.walk(node.value):
                        skip.add(id(inner))
    return skip


def derived_codes(path, names, values):
    """{code: first line} the module can raise."""
    tree = parse(path)
    skip = not_a_raise(tree)
    found = {}
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == "ifc" and node.attr in names:
            found.setdefault(values[node.attr], node.lineno)
        elif isinstance(node, ast.Call):
            label = getattr(node.func, "id", "") or getattr(node.func, "attr", "")
            if not (label.endswith("Refused") or label.endswith("Unreadable")):
                continue
            index = 2 if label.endswith("InterfaceRefused") else 0
            if len(node.args) <= index:
                continue
            arg = node.args[index]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                    and arg.value[:1].islower() and "_" in arg.value \
                    and " " not in arg.value:
                found.setdefault(arg.value, node.lineno)
    return found


def rows_by_module():
    pending = json.loads((ROOT / "docs/controls/pending.json")
                         .read_text(encoding="utf-8"))["controls"]
    out = {}
    for row in pending:
        if not row.get("module"):
            continue
        out.setdefault(row["module"], {}).setdefault(row["id"], set()).update(
            row.get("codes") or ())
    return out


def test_methods_naming(path, code):
    names, values = code_names_and_values()
    const = next((k for k in names if values.get(k) == code), None)
    tree = parse(path)
    out = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for inner in cls.body:
            if not isinstance(inner, ast.FunctionDef) or \
                    not inner.name.startswith("test_"):
                continue
            for sub in ast.walk(inner):
                hit = (isinstance(sub, ast.Attribute) and sub.attr == const) or \
                      (isinstance(sub, ast.Name) and sub.id == const) or \
                      (isinstance(sub, ast.Constant) and sub.value == code)
                if hit:
                    out.append("%s::%s" % (cls.name, inner.name))
                    break
    return sorted(set(out))


class Derived(unittest.TestCase):
    def setUp(self):
        self.names, self.values = code_names_and_values()
        self.rows = rows_by_module()

    def test_every_code_a_module_can_raise_is_named_by_a_row(self):
        missing = []
        for path in sorted(CORE.glob("*.py")):
            if path.name in SKIP:
                continue
            module = "core/" + path.name
            named = set()
            for codes in self.rows.get(module, {}).values():
                named |= codes
            for code, line in sorted(derived_codes(path, self.names,
                                                   self.values).items()):
                if code in named or (module, code) in UNREACHABLE or                         (module, code) in UNTESTED:
                    continue
                missing.append("%s:%d %s" % (module, line, code))
        self.assertEqual(missing, [], "a refusal no row names")

    def test_every_code_a_row_names_is_one_the_module_raises(self):
        stale = []
        for module, rows in sorted(self.rows.items()):
            if not module.endswith(".py") or not module.startswith("core/"):
                # a PowerShell hook or a shell gate: not a python module to walk
                continue
            path = ROOT / module
            if not path.is_file():
                continue
            real = set(derived_codes(path, self.names, self.values))
            for row_id, codes in sorted(rows.items()):
                for code in sorted(codes):
                    if code not in real:
                        stale.append("%s names %s, which %s does not raise"
                                     % (row_id, code, module))
        self.assertEqual(stale, [])

    def test_an_untested_entry_is_still_unnamed_by_a_test(self):
        for (module, code), reason in sorted(UNTESTED.items()):
            test_file = CORE / "tests" / ("test_" + Path(module).stem + ".py")
            self.assertTrue(test_file.is_file(), module)
            self.assertEqual(test_methods_naming(test_file, code), [],
                             "%s is tested now; write its row and drop the entry "
                             "(%s)" % (code, reason))

    def test_an_unreachable_entry_is_still_unnamed_by_a_test(self):
        for (module, code), reason in sorted(UNREACHABLE.items()):
            test_file = CORE / "tests" / ("test_" + Path(module).stem + ".py")
            self.assertTrue(test_file.is_file(), module)
            self.assertEqual(test_methods_naming(test_file, code), [],
                             "%s is tested now; write its row and drop the entry "
                             "(%s)" % (code, reason))


if __name__ == "__main__":
    unittest.main()
