"""COU-4: the approval path imports no council module and reads no council row.

Two proofs and one self-check:
  * no module under packages/arguspilot imports `council` except `council.py`
    itself (tests are not parsed);
  * the transitive call closure from every shipped approval entry point reaches
    no council module;
  * the bar evaluator's code names no council identifier, so it cannot read a
    council verdict row; and its checks take no council input.
The self-check feeds the walker a synthetic module that imports council, so a
walker that stopped seeing council imports could not pass.
"""
import ast
import tempfile
import unittest
from pathlib import Path

from _support import PKG, import_package

COUNCIL = {"council"}
ENTRY_POINTS = [
    ("dispatch_gate", "gate"),
    ("dispatch_gate", "main"),
    ("jira_plan", "main"),
    ("jira_intake", "main"),
    ("selected_set", "main"),
    ("validate_receipt", "main"),
    ("tier", "main"),
    # the bar's own command line, a shipped entry point like the others (COU-4)
    ("bar/cli", "main"),
]


def module_name(path):
    rel = path.relative_to(PKG).with_suffix("")
    return "/".join(rel.parts)


def load(path):
    try:
        return ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return None


def package_of(module):
    """The importer's package path-keys: `bar/cli` is in package `bar`, a
    top-level module is in the package root (`[]`)."""
    return [part for part in str(module or "").split("/") if part][:-1]


def import_map(node, module=""):
    """{local name: the module key it stands for}, a relative import resolved.

    The scan's question is what a module *reaches*, and a relative import names a
    module of the importer's own package: `from . import council` in
    `dispatch_gate` is `council` (the module the AT forbids), in `bar/cli` it is
    `bar/council`. A form the resolver cannot place is not silently dropped.
    """
    out = {}
    if isinstance(node, ast.Import):
        for alias in node.names:
            out[alias.asname or alias.name.split(".")[0]] = \
                alias.name.split(".")[0]
        return out
    if not isinstance(node, ast.ImportFrom):
        return out
    base = package_of(module)
    if node.level:
        base = base[:max(len(base) - (node.level - 1), 0)]
    if node.module:
        key = "/".join(base + [part for part in node.module.split(".") if part])
        for alias in node.names:
            out[alias.asname or alias.name.split(".")[0]] = key
        return out
    for alias in node.names:
        if alias.name == "*":
            continue
        out[alias.asname or alias.name] = "/".join(
            base + [alias.name.split(".")[0]])
    return out


def imports(node, module=""):
    """The module keys an import reaches, the importer's own path known."""
    return sorted(set(import_map(node, module).values()))


class Graph:
    def __init__(self, traces):
        self.traces = traces
        self.funcs = {}

    def funcs_of(self, mod):
        if mod not in self.funcs:
            fns = {}
            tree = self.traces.get(mod)
            if tree is not None:
                for node in tree.body:
                    if isinstance(node, ast.FunctionDef):
                        fns[node.name] = node
                    elif isinstance(node, ast.ClassDef):
                        for member in node.body:
                            if isinstance(member, ast.FunctionDef):
                                fns["%s.%s" % (node.name, member.name)] = member
            self.funcs[mod] = fns
        return self.funcs[mod]

    def closure(self, entries):
        seen, found = set(), []
        stack = list(entries)
        while stack:
            mod, fn = stack.pop()
            if (mod, fn) in seen:
                continue
            seen.add((mod, fn))
            tree = self.traces.get(mod)
            if tree is None or fn not in self.funcs_of(mod):
                continue
            for node in tree.body:
                found += [(mod, "<module>", name) for name in imports(node, mod)]
            body = self.funcs_of(mod)[fn]
            cls = fn.split(".")[0] if "." in fn else None
            imported = {}
            for node in ast.walk(body):
                for name in imports(node, mod):
                    found.append((mod, fn, name))
                imported.update(import_map(node, mod))
            for node in ast.walk(body):
                if not isinstance(node, ast.Call):
                    continue
                target = node.func
                if isinstance(target, ast.Name):
                    if target.id in self.funcs_of(mod):
                        stack.append((mod, target.id))
                    elif cls and "%s.%s" % (cls, target.id) in self.funcs_of(mod):
                        stack.append((mod, "%s.%s" % (cls, target.id)))
                elif isinstance(target, ast.Attribute) and \
                        isinstance(target.value, ast.Name):
                    if target.value.id == "self" and cls:
                        stack.append((mod, "%s.%s" % (cls, target.attr)))
                    else:
                        imported_mod = imported.get(target.value.id,
                                                    target.value.id)
                        if imported_mod in self.traces:
                            stack.append((imported_mod, target.attr))
        return found


def traces_on_disk():
    out = {}
    for path in PKG.rglob("*.py"):
        if "tests" in path.parts:
            continue
        out[module_name(path)] = load(path)
    return out


class Approval(unittest.TestCase):
    def test_only_the_council_module_imports_council(self):
        offenders = []
        for path in PKG.rglob("*.py"):
            if "tests" in path.parts or path.name == "council.py":
                continue
            tree = load(path)
            if tree is None:
                offenders.append((path.relative_to(PKG).as_posix(),
                                  "<unparseable>"))
                continue
            for node in ast.walk(tree):
                for name in imports(node, module_name(path)):
                    if name in COUNCIL:
                        offenders.append((path.relative_to(PKG).as_posix(),
                                          name))
        self.assertEqual(offenders, [])

    def test_no_approval_entry_point_reaches_a_council_module(self):
        graph = Graph(traces_on_disk())
        found = [(mod, fn, name) for mod, fn, name in
                 graph.closure(ENTRY_POINTS) if name in COUNCIL]
        self.assertEqual(found, [])

    def test_the_bar_names_no_council_identifier(self):
        tree = load(PKG / "dispatch_gate.py")
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.arg):
                names.add(node.arg)
        offending = sorted(name for name in names
                           if "council" in name.lower())
        self.assertEqual(offending, [])


class SelfCheck(unittest.TestCase):
    def test_the_walker_sees_a_planted_council_import(self):
        tree = ast.parse(
            "def gate(key):\n"
            "    return helper(key)\n"
            "\n"
            "def helper(key):\n"
            "    import council\n"
            "    return council.check_reply(key)\n")
        graph = Graph({"synthetic": tree})
        found = [name for _m, _f, name in
                 graph.closure([("synthetic", "gate")])]
        self.assertIn("council", found)

    def test_the_walker_sees_a_relative_council_import(self):
        """COU-4: `from . import council` is the same reach as `import council`."""
        self.assertEqual(imports(ast.parse("from . import council\n").body[0],
                                 "dispatch_gate"), ["council"])
        self.assertEqual(imports(ast.parse("from .council import verify\n").body[0],
                                 "dispatch_gate"), ["council"])
        tree = ast.parse(
            "def gate(key):\n"
            "    from . import council\n"
            "    return council.check_reply(key)\n")
        graph = Graph({"dispatch_gate": tree})
        found = [name for _m, _f, name in
                 graph.closure([("dispatch_gate", "gate")])]
        self.assertIn("council", found)
        # the twin: inside a subpackage the same dots name that package's module
        self.assertEqual(imports(ast.parse("from . import council\n").body[0],
                                 "bar/cli"), ["bar/council"])

    def test_the_shipped_scan_agrees_on_the_relative_form(self):
        """The command the bar ships (`bar/cli.py council`) sees the same file."""
        import_package()
        import bar.cli as bar_cli
        with tempfile.TemporaryDirectory(prefix="bvh-cou4-") as scratch:
            planted = Path(scratch) / "planted.py"
            planted.write_text("from . import council\n", encoding="utf-8")
            self.assertEqual(bar_cli.council_imports(scratch),
                             ["%s: council" % planted])
            self.assertEqual(imports(ast.parse(planted.read_text(
                encoding="utf-8")).body[0], "planted"), ["council"])


if __name__ == "__main__":
    unittest.main()
