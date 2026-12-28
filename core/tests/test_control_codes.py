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

UNREACHABLE = {
    ("core/seed_runner.py", "files_from_no_root"):
        "47: the registry refuses a `files_from` row it cannot resolve to a "
        "repository before any run (`control_registry --check`), so a checked "
        "tree never reaches the runner's own guard; it is the second line for a "
        "caller that builds a tree by hand",
    ("core/state_schema.py", "migration_incomplete"):
        "guards a migration that half-applies; `apply_migrations` writes the "
        "version marker with its statements, so no fixture can leave it behind",
    ("core/state_commands.py", "incidents_unmigrated"):
        "line 852: a fallback selected in an expression (`getattr(exc, 'code', "
        "None) or ...`) when the incidents reader throws without a code, never "
        "raised; the part carries it, the call returns",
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


def live_codes():
    """module -> the codes its live controls' seeds are refused with (CTL-1)."""
    out = {}
    for path in sorted((ROOT / "docs/controls/registry").glob("*.json")):
        for row in json.loads(path.read_text(encoding="utf-8"))["controls"]:
            code = (row.get("seed") or {}).get("expect_code")
            if row.get("state") == "live" and code:
                out.setdefault(row["module"], set()).add(code)
    return out


def _direct_imports(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
            names.update(alias.name for alias in node.names)
    return names


def _imports_module(tree, stem):
    """Does this test file reach the module — directly or through its kit?

    `test_backup_recipe.py` imports `backup_kit`, and the kit imports `backup`;
    a test that drives the module through its kit proves its code just the same.
    """
    imported = _direct_imports(tree)
    if stem in imported:
        return True
    for name in imported:
        helper = CORE / "tests" / (name + ".py")
        if not helper.is_file():
            continue
        try:
            if stem in _direct_imports(parse(helper)):
                return True
        except SyntaxError:
            continue
    return False


def test_methods_naming(module, code):
    """Every test that names the code, across core/tests, for this module only.

    Files are searched by import, not by name: `test_backup_recipe.py` proves a
    backup code as well as `test_backup.py` does. A code name shared by several
    modules (argument_missing, request_invalid, lease_invalid) counts only in a
    test file that imports the module, so a mention in another module's suite is
    not evidence for this one.
    """
    names, values = code_names_and_values()
    const = next((k for k in names if values.get(k) == code), None)
    stem = Path(module).stem
    out = []
    for test_file in sorted((CORE / "tests").glob("test_*.py")):
        try:
            tree = parse(test_file)
        except SyntaxError:
            continue
        if not _imports_module(tree, stem):
            continue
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
                        out.append("%s::%s::%s" % (test_file.name, cls.name,
                                                   inner.name))
                        break
    return sorted(set(out))


class Derived(unittest.TestCase):
    def setUp(self):
        self.names, self.values = code_names_and_values()
        self.rows = rows_by_module()

    def test_every_code_a_module_can_raise_is_named_by_a_row(self):
        missing, live = [], live_codes()
        for path in sorted(CORE.glob("*.py")):
            if path.name in SKIP:
                continue
            module = "core/" + path.name
            named = set(live.get(module, ()))
            for codes in self.rows.get(module, {}).values():
                named |= codes
            for code, line in sorted(derived_codes(path, self.names,
                                                   self.values).items()):
                if code in named or (module, code) in UNREACHABLE:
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

    def test_an_unreachable_entry_is_still_unnamed_by_a_test(self):
        for (module, code), reason in sorted(UNREACHABLE.items()):
            self.assertEqual(test_methods_naming(module, code), [],
                             "%s is tested now; write its row and drop the entry "
                             "(%s)" % (code, reason))


class SeedHooks(unittest.TestCase):
    """46: a seed whose tree must PASS the hook step carries the SHIPPED hook
    and the engine it runs (r41's launch proves a hook by its digest and then
    probes it), named by `files_from` so no second copy of either exists."""

    IDS = {"ctl-run-1-launch-gate", "ctl-run-1-surface-without-producer",
           "ctl-sto-2-run-child-exit", "ctl-sto-2-run-ttl",
           "ctl-4-probe-record-missing", "ctl-4-record-unwritable"}
    NEEDED = {".git/hooks/pre-push": ".githooks/pre-push",
              "core/hooks_check.py": "core/hooks_check.py",
              "core/scan_engine.py": "core/scan_engine.py"}

    def test_the_hook_step_seeds_carry_the_shipped_hook_and_its_engine(self):
        seen = set()
        for path in sorted((ROOT / "docs/controls/registry").glob("*.json")):
            for row in json.loads(path.read_text(encoding="utf-8"))["controls"]:
                if row["id"] not in self.IDS:
                    continue
                for part in ("seed", "twin"):
                    spec = row.get(part) or {}
                    files_from = spec.get("files_from") or {}
                    for name, source in self.NEEDED.items():
                        self.assertEqual(files_from.get(name), source,
                                         "%s %s %s" % (row["id"], part, name))
                        self.assertTrue((ROOT / source).is_file(), source)
                    self.assertNotIn(".git/hooks/pre-push",
                                     spec.get("files") or {},
                                     "%s %s spells a second hook copy"
                                     % (row["id"], part))
                    self.assertIn("hooksPath",
                                  (spec.get("files") or {}).get(".git/config", ""),
                                  "%s %s" % (row["id"], part))
                seen.add(row["id"])
        self.assertEqual(seen, self.IDS, "a seed is missing from the registry")


if __name__ == "__main__":
    unittest.main()
