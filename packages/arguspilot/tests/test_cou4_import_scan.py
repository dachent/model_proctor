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
import unittest
from pathlib import Path

from _support import PKG

COUNCIL = {"council"}
ENTRY_POINTS = [
    ("dispatch_gate", "gate"),
    ("dispatch_gate", "main"),
    ("jira_plan", "main"),
    ("jira_intake", "main"),
    ("selected_set", "main"),
    ("validate_receipt", "main"),
    ("tier", "main"),
]


def module_name(path):
    rel = path.relative_to(PKG).with_suffix("")
    return "/".join(rel.parts)


def load(path):
    try:
        return ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return None


def imports(node):
    if isinstance(node, ast.Import):
        return [a.name.split(".")[0] for a in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
        return [node.module.split(".")[0]]
    return []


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
                found += [(mod, "<module>", name) for name in imports(node)]
            body = self.funcs_of(mod)[fn]
            cls = fn.split(".")[0] if "." in fn else None
            imported = {}
            for node in ast.walk(body):
                for name in imports(node):
                    found.append((mod, fn, name))
                    imported[name] = name
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in getattr(node, "names", []):
                        imported[(alias.asname or alias.name).split(".")[0]] = \
                            alias.name.split(".")[0]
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
                for name in imports(node):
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


if __name__ == "__main__":
    unittest.main()
