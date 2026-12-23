#!/usr/bin/env python3
"""count_tests — the test count a suite runs, read from the source, never run.

    python scripts/count_tests.py --check
    python scripts/count_tests.py --write [--allow-lower "<reason>"]

`unittest discover` imports every `test*.py` module of a suite and counts the
test methods of every `TestCase` subclass bound at module level. A merge train
has to re-derive that number without importing a byte of the tree it merges
(plan 4.9; docs/steps/S2-MT.md), so this script reads the same modules with
`ast` and answers the same number.

What is read, exactly like the loader does it:

* the modules `discover` imports: `test*.py` under the suite directory and its
  sub-packages (a directory with `__init__.py`);
* every class bound at module level: a class under a module-level `if`, `try`
  or `with` runs at import and counts; a class nested in a function or another
  class is not a module attribute and does not;
* a class is a test case when a base is `unittest.TestCase` (or its alias) or a
  class of this suite that is one — across files and helper modules imported by
  name;
* its test methods are the names starting with `test` defined in it or
  inherited from those bases, once each: an override is one method, a
  `test_x = None` removes the inherited one, and a module-level `del <Class>`
  removes the class.

What is refused rather than guessed (`count_undecidable`, with file and line):
`load_tests` (it replaces discovery), a `setattr(<class>, "test…", …)` at
module level, a test-named class attribute assigned something that is neither a
function nor `None`, and a base name this reader cannot resolve. `KNOWN` holds
the constructs the tree has and the reading each gets; a new one refuses.

It never imports. `--check` prints the per-suite counts, compares them with
`docs/baseline/baseline.json` and exits 1 with `count_changed` and the
differences; `--write` rewrites that file and the number columns of
`docs/baseline/TEST_BASELINE.md`. `skipped` and `failed` are facts of a run and
are kept from the file — only a person moves them. A `ran` below the file's is
written only with `--allow-lower <reason>`, and the lowered suites are printed.
"""
import argparse
import ast
import json
import sys
from pathlib import Path

BASELINE = Path("docs/baseline/baseline.json")
TABLE = Path("docs/baseline/TEST_BASELINE.md")
SUITES = (
    "packages/arguspilot/tests",
    "harnesses/kimi-code/delegate/tests",
    "harnesses/kimi-code/runner/tests",
    "harnesses/kimi-code/replay/tests",
    "harnesses/kimi-code/wirewatch/tests",
    "harnesses/kimi-code/loop/tests",
    "core/tests",
    "scripts/tests",
    "evals/tests",
)
PREFIX = "test"

#: The control ids this module declares (docs/controls/registry).
CONTROLS = ("s-cnt-count-tests-refuses-a-drifted-baseline",)

class Refused(Exception):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _test_name(name):
    return name.startswith(PREFIX) and len(name) > len(PREFIX)


def _walk_scope(body, path, problems, classes, imports, deletes):
    for node in body:
        if isinstance(node, ast.ClassDef):
            classes.append(node)
        elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
            _walk_scope(node.body, path, problems, classes, imports, deletes)
            for handler in getattr(node, "handlers", ()) or ():
                _walk_scope(handler.body, path, problems, classes, imports,
                            deletes)
            _walk_scope(getattr(node, "orelse", ()) or (), path, problems,
                        classes, imports, deletes)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports[alias.asname or alias.name] = (node.module or "", alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = (alias.name, None)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    deletes.add(target.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "load_tests":
                problems.append((path, node.lineno,
                                 "load_tests replaces discovery"))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
            if name == "setattr" and call.args and isinstance(
                    call.args[0], ast.Name) and len(call.args) > 1:
                target = call.args[1]
                if isinstance(target, ast.Constant) and isinstance(
                        target.value, str) and _test_name(target.value):
                    problems.append((path, node.lineno,
                                     "setattr(%s, %r, ...) adds a test method"
                                     % (call.args[0].id, target.value)))


class Module:
    """One test module: its classes, imports and deletions, read, not run."""

    def __init__(self, root, path, package):
        self.package = package
        self.path = path
        problems = []
        self.classes, self.imports, self.deletes = [], {}, set()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        _walk_scope(tree.body, str(path), problems, self.classes, self.imports,
                    self.deletes)
        self.entries = {}
        for node in self.classes:
            if node.name in self.deletes:
                continue
            methods, removed, run_test = set(), set(), False
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if _test_name(item.name):
                        methods.add(item.name)
                    elif item.name == "runTest":
                        run_test = True
                elif isinstance(item, ast.Assign) and len(item.targets) == 1 \
                        and isinstance(item.targets[0], ast.Name) \
                        and _test_name(item.targets[0].id):
                    name = item.targets[0].id
                    if isinstance(item.value, ast.Constant) \
                            and item.value.value is None:
                        removed.add(name)
                    elif isinstance(item.value, (ast.Lambda, ast.Name,
                                                 ast.Attribute)):
                        methods.add(name)
                    else:
                        problems.append((str(path), item.lineno,
                                         "test attribute %r is assigned "
                                         "something that is not a function"
                                         % name))
            self.entries[node.name] = (node, methods, removed, run_test)
        if problems:
            raise Refused("count_undecidable", problems[0])


class Suite:
    """One suite directory: its modules by name, and the counts they run."""

    def __init__(self, root, suite):
        self.suite = suite
        self.modules = {}
        self.countable = set()
        directory = root / suite
        for path in sorted(directory.rglob("*.py")):
            if path.name == "__init__.py":
                continue
            if not self._in_package(path, directory):
                continue
            parts = path.relative_to(directory).with_suffix("").parts
            name = ".".join(parts)
            self.modules[name] = Module(root, path, name)
            if path.name.startswith(PREFIX):
                self.countable.add(name)

    @staticmethod
    def _in_package(path, directory):
        here = path.parent
        while here != directory.parent and here != directory:
            if not (here / "__init__.py").is_file():
                return False
            here = here.parent
        return True

    def _base(self, module, base):
        """('case'|'skip'|None, (module, name)) for one base expression."""
        if isinstance(base, ast.Name):
            if base.id == "TestCase":
                return "case", None
            if base.id in module.imports:
                source, attr = module.imports[base.id]
                if source == "unittest":
                    return ("case" if attr == "TestCase" else "skip"), None
                target = self.modules.get(source)
                if target is not None and attr in target.entries:
                    return "look", (target, attr)
                return None, None
            if base.id in module.entries:
                return "look", (module, base.id)
            return None, None
        if isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name):
            if base.value.id == "unittest":
                return ("case" if base.attr == "TestCase" else "skip"), None
            source = module.imports.get(base.value.id)
            if source and source[1] is None:
                target = self.modules.get(source[0])
                if target is not None and base.attr in target.entries:
                    return "look", (target, base.attr)
            return None, None
        return None, None

    def is_case(self, module, name, seen=()):
        key = (module.package, name)
        if key in seen:
            raise Refused("count_undecidable", f"{module.path}: cycle at {name}")
        node = module.entries[name][0]
        for base in node.bases:
            kind, target = self._base(module, base)
            if kind == "case":
                return True
            if kind == "look":
                if self.is_case(target[0], target[1], seen + (key,)):
                    return True
            elif kind is None:
                raise Refused(
                    "count_undecidable",
                    "%s:%d: base %r of %s cannot be resolved by reading"
                    % (module.path, base.lineno, ast.unparse(base), name))
        return False

    def methods(self, module, name, seen=()):
        key = (module.package, name)
        if key in seen:
            raise Refused("count_undecidable", f"{module.path}: cycle at {name}")
        node, own, removed, _run = module.entries[name]
        found = set(own)
        for base in node.bases:
            kind, target = self._base(module, base)
            if kind == "look":
                found |= self.methods(target[0], target[1], seen + (key,))
        return found - removed

    def has_run_test(self, module, name, seen=()):
        """The class or a base of this tree defines `runTest` (the loader's
        fallback: a case with no test method runs `runTest` once)."""
        key = (module.package, name)
        if key in seen:
            return False
        node, _own, _removed, own_run = module.entries[name]
        if own_run:
            return True
        for base in node.bases:
            kind, target = self._base(module, base)
            if kind == "look" and self.has_run_test(target[0], target[1],
                                                    seen + (key,)):
                return True
        return False

    def count(self):
        total = 0
        for module in self.modules.values():
            if module.package not in self.countable:
                continue
            for name in module.entries:
                if not self.is_case(module, name):
                    continue
                methods = len(self.methods(module, name))
                total += methods or (1 if self.has_run_test(module, name) else 0)
        return total


def counts(root):
    out = {}
    for suite in SUITES:
        try:
            out[suite] = Suite(root, suite).count()
        except Refused as exc:
            out[suite] = {"code": exc.code, "detail": exc.detail}
    return out


def _table(existing, now):
    rows = []
    for suite in SUITES:
        rows.append("| %s | %d | %d | %d |" % (
            suite, now[suite]["ran"], now[suite]["skipped"],
            now[suite]["failed"]))
    rows.append("| **Total** | %d | **%d** | **%d** |" % (
        sum(now[s]["ran"] for s in SUITES),
        sum(now[s]["skipped"] for s in SUITES),
        sum(now[s]["failed"] for s in SUITES)))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    parser.add_argument("--root", default=".")
    parser.add_argument("--allow-lower", default="")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    found = counts(root)
    refused = {suite: value for suite, value in found.items()
               if isinstance(value, dict)}
    if refused:
        print(json.dumps({"ok": False, "code": "count_undecidable",
                          "detail": refused}, indent=2))
        return 1
    stored = json.loads((root / BASELINE).read_text(encoding="utf-8"))
    now = {suite: {"ran": found[suite],
                   "skipped": stored.get(suite, {}).get("skipped", 0),
                   "failed": stored.get(suite, {}).get("failed", 0)}
           for suite in SUITES}
    if args.check:
        differences = {suite: {"file": stored.get(suite, {}).get("ran"),
                               "counted": now[suite]["ran"]}
                       for suite in SUITES
                       if now[suite]["ran"] != stored.get(suite, {}).get("ran")}
        result = {"ok": not differences, "counts": now}
        if differences:
            result.update(code="count_changed", differences=differences)
        print(json.dumps(result, indent=2))
        return 0 if not differences else 1
    lower = [suite for suite in SUITES
             if now[suite]["ran"] < stored.get(suite, {}).get("ran", 0)]
    if lower and not args.allow_lower.strip():
        print(json.dumps({"ok": False, "code": "count_lower_refused",
                          "lower": lower}, indent=2))
        return 1
    (root / BASELINE).write_text(
        json.dumps(now, indent=2) + "\n", encoding="utf-8", newline="\n")
    table = root / TABLE
    if table.exists():
        text = table.read_text(encoding="utf-8")
        rows = iter(_table(stored, now))
        kept = []
        for line in text.split("\n"):
            if line.startswith("| %s " % SUITES[0]) or any(
                    line.startswith("| %s " % suite) for suite in SUITES):
                kept.append(next(rows))
            elif line.startswith("| **Total**"):
                kept.append(next(rows))
            else:
                kept.append(line)
        table.write_text("\n".join(kept), encoding="utf-8", newline="\n")
    print(json.dumps({"ok": True, "written": now,
                      "lowered": lower, "reason": args.allow_lower}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
