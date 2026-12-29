"""No reachable council or disproof import: the merged tree, and an entry-point walk.

The walk is the source's accept-path idea (arguspilot's test_import_graph), narrowed
to this port: every module under packages/arguspilot is parsed, and the transitive
closure of calls from each shipped entry point is followed through intra-module
calls and calls into the other ported modules. A self-check feeds the walker a
synthetic module that imports a council module, so a walker that stopped seeing
council imports could not pass.
"""
import ast
import unittest
from pathlib import Path

from _support import PKG

COUNCIL = {"council_verify", "council_classify", "council_packet", "convene_council"}
CUT = COUNCIL | {"disproof_verify", "arguspilot_lite", "native_bridge", "rebaseline_core"}
ENTRY_POINTS = [
    ("dispatch_gate", "gate"),
    ("dispatch_gate", "main"),
    ("jira_plan", "main"),
    ("jira_intake", "main"),
    ("selected_set", "main"),
    ("validate_receipt", "main"),
    # the bar's own command line: a cut module reached from there escaped the
    # walk while it was left out (COU-4)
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
    """The importer's package parts: `bar/cli` is in `bar`, a root module in [].

    COU-4's scan must see a relative import: `from . import council_verify` in
    `dispatch_gate` reaches the council module, and dropping it was the hole.
    """
    return [part for part in str(module or "").split("/") if part][:-1]


def imports(node, module=""):
    """The module keys an import reaches, the importer's own path known."""
    if isinstance(node, ast.Import):
        return [a.name.split(".")[0] for a in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    base = package_of(module)
    if node.level:
        base = base[:max(len(base) - (node.level - 1), 0)]
    if node.module:
        return ["/".join(base + [p for p in node.module.split(".") if p])]
    return [("/".join(base + [a.name.split(".")[0]]))
            for a in node.names if a.name != "*"]


class Graph:
    def __init__(self, traces):
        self.traces = traces
        self.funcs = {}

    def funcs_of(self, mod):
        if mod not in self.funcs:
            fns = {}
            tree = self.traces.get(mod)
            if tree is not None:
                for n in tree.body:
                    if isinstance(n, ast.FunctionDef):
                        fns[n.name] = n
                    elif isinstance(n, ast.ClassDef):
                        for m in n.body:
                            if isinstance(m, ast.FunctionDef):
                                fns[f"{n.name}.{m.name}"] = m
            self.funcs[mod] = fns
        return self.funcs[mod]

    def closure(self, entries):
        seen, found, entered = set(), [], set()
        stack = list(entries)
        while stack:
            mod, fn = stack.pop()
            if (mod, fn) in seen:
                continue
            seen.add((mod, fn))
            tree = self.traces.get(mod)
            if tree is None or fn not in self.funcs_of(mod):
                continue
            if mod not in entered:
                entered.add(mod)
                for n in tree.body:
                    found += [(mod, "<module>", a)
                              for a in imports(n, mod)]
            node = self.funcs_of(mod)[fn]
            cls = fn.split(".")[0] if "." in fn else None
            imported = {}
            for n in ast.walk(node):
                for a in imports(n, mod):
                    found.append((mod, fn, a))
                    imported[a] = a
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    for al in getattr(n, "names", []):
                        imported[(al.asname or al.name).split(".")[0]] = al.name.split(".")[0]
            for n in ast.walk(node):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                if isinstance(f, ast.Name):
                    if f.id in self.funcs_of(mod):
                        stack.append((mod, f.id))
                    elif cls and f"{cls}.{f.id}" in self.funcs_of(mod):
                        stack.append((mod, f"{cls}.{f.id}"))
                elif isinstance(f, ast.Attribute):
                    if isinstance(f.value, ast.Name) and f.value.id == "self" and cls:
                        stack.append((mod, f"{cls}.{f.attr}"))
                    elif isinstance(f.value, ast.Name):
                        target = imported.get(f.value.id, f.value.id)
                        if target in self.traces:
                            stack.append((target, f.attr))
        return found


def traces_on_disk():
    out = {}
    for p in PKG.rglob("*.py"):
        if "tests" in p.parts:
            continue
        out[module_name(p)] = load(p)
    return out


class NoCouncilImport(unittest.TestCase):
    def test_no_module_imports_a_cut_module(self):
        offenders = []
        for p in PKG.rglob("*.py"):
            if "tests" in p.parts:
                continue
            tree = load(p)
            if tree is None:
                offenders.append((p, "<unparseable>"))
                continue
            for n in ast.walk(tree):
                for a in imports(n, module_name(p)):
                    if a in CUT:
                        offenders.append((p.relative_to(PKG).as_posix(), a))
        self.assertEqual(offenders, [])

    def test_no_entry_point_reaches_a_cut_module(self):
        g = Graph(traces_on_disk())
        found = [(m, f, a) for m, f, a in g.closure(ENTRY_POINTS) if a in CUT]
        self.assertEqual(found, [])

    def test_the_walker_does_see_council_when_it_is_there(self):
        # Self-check: a synthetic entry function calls a helper that imports the
        # council module from inside its body; the walker must report it.
        tree = ast.parse(
            "def gate(key):\n"
            "    return helper(key)\n"
            "\n"
            "def helper(key):\n"
            "    import council_verify\n"
            "    return council_verify.verify(key)\n")
        g = Graph({"synthetic": tree})
        found = [a for _m, _f, a in g.closure([("synthetic", "gate")])]
        self.assertIn("council_verify", found)

    def test_a_relative_import_reaches_the_cut_module_too(self):
        """COU-4's hole: `from . import x` and `from .x import y` were dropped.

        A walker that only reads `level == 0` sees neither, so a cut module
        imported relatively escapes; take the `node.level` branch out of
        `imports()` and this is red.
        """
        dot_only = ast.parse("from . import council_verify\n").body[0]
        self.assertIn("council_verify", imports(dot_only, "dispatch_gate"))
        dotted = ast.parse("from .council_verify import verify\n").body[0]
        self.assertIn("council_verify", imports(dotted, "dispatch_gate"))
        # inside a subpackage the same form names the subpackage's module
        nested = ast.parse("from . import council\n").body[0]
        self.assertEqual(imports(nested, "bar/cli"), ["bar/council"])
        # and the entry list carries the bar's own command line
        self.assertIn(("bar/cli", "main"), ENTRY_POINTS)


if __name__ == "__main__":
    unittest.main()
