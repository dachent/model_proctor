"""A public function no product path calls is a clause nobody runs (n118).

The reader's scan (`docs/traceability/reviews/audit-callers.md`; its hits in
`docs/controls/uncalled.json`) found public functions and methods in `core/` and
`packages/arguspilot/` that no production file reaches. This file holds that
list and is red in both directions:

* a public function defined now that no caller reaches and the list does not
  hold is **new** -- the regression the guard exists for;
* a listed function that a caller reaches now is **repaired** -- the list must
  lose it, or the report would keep a gap that is closed.

The scan is name-based (a callee or an attribute), so it is coarser than the
reader's class-resolved reading: the list is what this scan sees, with the
reader's group and reason where the two agree, and its `source` says so.
"""
import ast
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIST = ROOT / "docs" / "controls" / "uncalled.json"
TARGETS = ("core", "packages/arguspilot")
CALLERS = ("core", "packages/arguspilot", "scripts", "harnesses")
SKIP = re.compile(r"(^|[\\/])(tests|fixtures)([\\/]|$)")
ALSO_SKIP = {"core/contract_suite.py"}


def _files(roots):
    for root in roots:
        base = ROOT / root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if SKIP.search(rel) or rel in ALSO_SKIP:
                continue
            yield rel, path


def definitions():
    out = []
    for rel, path in _files(TARGETS):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for parent in ast.walk(tree):
            if not isinstance(parent, (ast.Module, ast.ClassDef)):
                continue
            for node in getattr(parent, "body", []):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and not node.name.startswith("_"):
                    out.append((rel, node.lineno, node.name))
    return out


def calls():
    """file -> name -> lines where the name is a callee or an attribute."""
    out = {}
    for rel, path in _files(CALLERS):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        table = out.setdefault(rel, {})
        for node in ast.walk(tree):
            name = None
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    name = func.id
                elif isinstance(func, ast.Attribute):
                    name = func.attr
            elif isinstance(node, ast.Attribute):
                name = node.attr
            if name:
                table.setdefault(name, set()).add(getattr(node, "lineno", 0))
    return out


class PublicCallers(unittest.TestCase):
    def setUp(self):
        self.known = json.loads(LIST.read_text(encoding="utf-8"))["symbols"]
        self.index = calls()
        self.defs = definitions()

    def reached(self, rel, line, name):
        total = 0
        for other, table in self.index.items():
            lines = table.get(name)
            if not lines:
                continue
            total += len(lines - {line}) if other == rel else len(lines)
        return total

    def test_no_new_public_function_is_left_uncalled(self):
        new = []
        for rel, line, name in self.defs:
            key = "%s::%s" % (rel, name)
            if key in self.known:
                continue
            if self.reached(rel, line, name) == 0:
                new.append(key)
        self.assertEqual(sorted(set(new)), [], "a public function no product "
                         "path reaches, and the list does not hold it: %s"
                         % ", ".join(sorted(set(new))))

    def test_every_listed_function_is_still_uncalled(self):
        called = []
        for key in self.known:
            rel, _, name = key.partition("::")
            hit = [one for one in self.defs
                   if one[0] == rel and one[2] == name]
            if not hit:
                called.append(key + " (not defined any more)")
                continue
            if any(self.reached(rel, one[1], name) for one in hit):
                called.append(key)
        self.assertEqual(sorted(called), [], "listed as uncalled, but a caller "
                         "reaches it now: %s" % ", ".join(sorted(called)))


if __name__ == "__main__":
    unittest.main()
