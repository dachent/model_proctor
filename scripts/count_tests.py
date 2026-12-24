#!/usr/bin/env python3
"""count_tests — the test count a suite runs, read from the source, never run.
    python scripts/count_tests.py --check
    python scripts/count_tests.py --write [--allow-lower "<reason>"]
`unittest discover` imports every `test*.py` module of a suite and counts the
test methods of every TestCase subclass bound at module level. A merge train
re-derives that number without importing a byte of the tree it merges (plan
4.9; docs/steps/S2-MT.md), so this script reads the modules with `ast`.
A **closed list of understood forms**; anything else that can touch a test class
or a test name is refused with file and line (`count_undecidable`): module-level
class statements, imports, functions and plain assignments in order (the later
binding wins), `A = B`, a star import of a module of this tree, `del`, a class or
import under a constant condition (`if __name__ == "__main__":` is skipped), and
a class body of def/assignments/docstring/nested class, where a
constant `test_x` hides an inherited method and `del test_x` removes a name
bound there, methods resolved by C3 MRO; unittest's decorators, `mock.patch`,
`staticmethod`/`classmethod`; bases that are builtins, the standard library or
classes of this tree (read by the suite's import path). `setattr`,
`type(a, b, c)`, `globals()`, `locals()`, `vars()`, `exec`, `eval`, an attribute
write or del outside a function, a `__dir__`, `load_tests`, a module-level
SkipTest, a syntax error and a bad encoding are refused. It never imports. `--check` prints the counts and exits 1 with `count_changed`;
`--write` rewrites `docs/baseline/baseline.json` and the number columns of
`docs/baseline/TEST_BASELINE.md`, keeping key order, row order and
`skipped`/`failed` (a lower `ran` needs `--allow-lower <reason>`). A tests
directory the baseline does not name is `suite_unlisted`; a named suite with no
directory is `suite_missing`.
"""
import argparse
import ast
import builtins
import json
import sys
from pathlib import Path
BASELINE = Path("docs/baseline/baseline.json")
TABLE = Path("docs/baseline/TEST_BASELINE.md")
PREFIX = "test"
CONTROLS = ("s-cnt-count-tests-refuses-a-drifted-baseline",)
METHOD_DECORATORS = ("skip", "skipIf", "skipUnless", "expectedFailure", "patch",
                     "staticmethod", "classmethod")
CLASS_DECORATORS = ("skip", "skipIf", "skipUnless")
HOOKS = ("__init_subclass__", "__getattr__", "__getattribute__", "__dir__", "__set_name__")
METACLASSES = ("type", "ABCMeta")
class Refused(Exception):
    def __init__(self, code, detail):
        super().__init__(detail); self.code, self.detail = code, detail
def _refuse(code, where, line, why): raise Refused(code, f"{where}:{line}: {why}")
def _is_test(name): return name.startswith(PREFIX)
def _guarded(node, where, why):
    for inner in ast.walk(node):
        binds = None
        if isinstance(inner, (ast.ClassDef, ast.Import, ast.ImportFrom)):
            binds = getattr(inner, "name", None) or "an import"
        elif isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)): binds = inner.name
        elif isinstance(inner, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = inner.targets if isinstance(inner, ast.Assign) else [inner.target]
            for target in targets:
                if isinstance(target, ast.Name): binds = target.id
        elif isinstance(inner, ast.NamedExpr) and isinstance(inner.target, ast.Name):
            binds = inner.target.id
        elif isinstance(inner, (ast.For, ast.AsyncFor)) and isinstance(
                inner.target, ast.Name):
            binds = inner.target.id
        if isinstance(inner, (ast.ClassDef, ast.Import, ast.ImportFrom)) or (
                binds and binds.startswith(PREFIX)):
            _refuse("count_undecidable", where, node.lineno, "%s: a %s binds %r"
                    % (why, type(node).__name__, binds))
def _dangerous_in(node):
    return next((_dangerous(i) for i in ast.walk(node)
                 if isinstance(i, ast.Call) and _dangerous(i)), None)
def _dotted(node):
    if isinstance(node, ast.Name): return node.id
    if isinstance(node, ast.Attribute):
        left = _dotted(node.value)
        return left + "." + node.attr if left else None
    return None
def _main_guard(node):
    return (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__"
            and [_dotted(c) for c in node.test.comparators] == ["__main__"])
def _dangerous(call):
    name = (_dotted(call.func) or "").split(".")[-1]
    if name in ("exec", "eval", "setattr", "delattr"): return name
    if name == "type":
        return name if len(call.args) == 3 or any(
            isinstance(a, ast.Starred) for a in call.args) else None
    if name in ("globals", "locals", "vars") and not call.args: return name
    return None
class Klass:
    def __init__(self, node, where):
        self.node, self.where, self.name = node, where, node.name
        self.bases, self.keywords, self.decorators = (node.bases, node.keywords,
                                                      node.decorator_list)
        self.own, self.run_test, self.hazards = {}, False, []
        for decorator in self.decorators:
            name = _dotted(decorator.func if isinstance(decorator, ast.Call) else decorator) or ""
            if name.split(".")[-1] not in CLASS_DECORATORS:
                self.hazards.append((node.lineno, "class decorator %r" % name))
        for keyword in self.keywords:
            if not (isinstance(keyword.value, ast.Name)
                    and keyword.value.id in METACLASSES):
                self.hazards.append((node.lineno, "class keyword %r" % keyword.arg))
        for item in node.body: self._statement(item)
    def _statement(self, item):
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            matters = _is_test(item.name) or item.name == "runTest"
            for decorator in item.decorator_list:
                name = _dotted(decorator.func if isinstance(decorator, ast.Call)
                               else decorator) or ""
                if matters and name.split(".")[-1] not in METHOD_DECORATORS:
                    self.hazards.append((item.lineno, "method decorator %r" % name))
            if item.name in HOOKS: self.hazards.append((item.lineno, "a %s hook" % item.name))
            if _is_test(item.name): self.own[item.name] = True
            elif item.name == "runTest": self.run_test = True
        elif isinstance(item, ast.Assign):
            for target in item.targets:
                if isinstance(target, ast.Name) and _is_test(target.id):
                    if isinstance(item.value, ast.Constant): self.own[target.id] = False
                    elif isinstance(item.value, ast.Lambda): self.own[target.id] = True
                    else: self.hazards.append((item.lineno, "a test name bound to a call"))
        elif isinstance(item, ast.AnnAssign):
            if item.value is not None and isinstance(item.target, ast.Name)                     and _is_test(item.target.id):
                if isinstance(item.value, ast.Constant):
                    self.own[item.target.id] = False
                elif isinstance(item.value, ast.Lambda): self.own[item.target.id] = True
                else: self.hazards.append((item.lineno, "a test name bound to a call"))
        elif isinstance(item, ast.Delete):
            for target in item.targets:
                if isinstance(target, ast.Name) and _is_test(target.id):
                    self.own.pop(target.id, None)   # a base's method inherits
        elif isinstance(item, (ast.ClassDef, ast.Pass)) or (
                isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant)):
            pass  # a nested class, `pass`, a docstring
        else:
            _dangerous_in(item) and _refuse("count_undecidable", self.where,
                                            item.lineno, "a side effect")
            _guarded(item, self.where, "a class body")
class Module:
    """The bindings a module leaves at import."""
    def __init__(self, path, name, reader=None, suite_dir=None):
        self.path, self.name = path, name
        self.reader, self.suite_dir = reader, suite_dir
        self.bindings, self.classes, self.star = {}, [], []
        try: text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise Refused("count_undecidable", f"{path}: cannot be read as UTF-8: {exc}") from None
        try: tree = ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            raise Refused("count_undecidable",
                          f"{path}:{exc.lineno}: syntax error: {exc.msg}") from None
        self._scope(tree.body, str(path))
    def _scope(self, body, where):
        for node in body:
            if not _main_guard(node): self._statement(node, where)
    def _statement(self, node, where):
        if isinstance(node, ast.ClassDef):
            klass = Klass(node, where)
            self.classes.append(klass)
            self.bindings[klass.name] = ("class", klass)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                self.bindings[alias.asname or alias.name.split(".")[0]] = ( "module", alias.name)
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names):
                self.star.append(node.module)
                if self.reader is not None and self.suite_dir is not None:
                    self.bindings.update(self.reader.star_entries( node.module, self.suite_dir))
                return
            for alias in node.names:
                self.bindings[alias.asname or alias.name] = ( "ref", node.module, alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "__dir__":
                _refuse("count_undecidable", where, node.lineno, "a module-level __dir__")
            self.bindings[node.name] = ("plain",)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for part in list(targets) + ([node.value] if node.value else []):
                for inner in ast.walk(part):
                    name = _dangerous(inner) if isinstance(inner, ast.Call) else None
                    if name:
                        _refuse("count_undecidable", where, node.lineno, f"module-level {name}()")
            for target in targets:
                if isinstance(target, ast.Attribute):
                    _refuse("count_undecidable", where, node.lineno,
                            "an attribute assignment outside a function could "
                            "add a test")
                if isinstance(target, ast.Subscript):
                    key, base = target.slice, target.value
                    if isinstance(key, ast.Constant) and isinstance(key.value, str) \
                            and _is_test(key.value):
                        _refuse("count_undecidable", where, node.lineno,
                                "an assignment to a name starting with test")
                    if isinstance(base, ast.Call) or ( isinstance(base, ast.Name)
                            and self.bindings.get(base.id, ("plain",))[0]
                            == "class"):
                        _refuse("count_undecidable", where, node.lineno,
                                "an assignment into a class outside a function")
                    continue
                if isinstance(target, (ast.Tuple, ast.List)):
                    self._unpack(target, node.value, where, node.lineno)
                    continue
                if not isinstance(target, ast.Name):
                    _refuse("count_undecidable", where, node.lineno,
                            "an assignment outside a function that could add a test")
                if target.id == "__dir__":
                    _refuse("count_undecidable", where, node.lineno, "an assigned __dir__")
                if isinstance(node, ast.AnnAssign) and node.value is None:
                    continue          # an annotation without a value binds nothing
                self.bindings[target.id] = self._value(node.value)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Attribute):
                    _refuse("count_undecidable", where, node.lineno,
                            "deleting an attribute outside a function could "
                            "remove a test")
                if isinstance(target, ast.Name): self.bindings[target.id] = ("removed",)
        elif isinstance(node, (ast.If, ast.Try, ast.For, ast.While, ast.With)):
            self._conditional(node, where)
        elif isinstance(node, ast.Raise):
            raised = _dotted(node.exc.func if isinstance(node.exc, ast.Call) else node.exc) or ""
            if raised.split(".")[-1] == "SkipTest":
                _refuse("count_undecidable", where, node.lineno, "a module-level SkipTest")
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            name = _dangerous(node.value)
            if name: _refuse("count_undecidable", where, node.lineno, f"module-level {name}()")
        elif isinstance(node, (ast.Pass, ast.Global, ast.Nonlocal, ast.Assert)): return
        else:
            _dangerous_in(node) and _refuse("count_undecidable", where,
                                            node.lineno, "a side effect")
            _guarded(node, where, "module level")
    def _value(self, value):
        if isinstance(value, ast.Name) and value.id in self.bindings:
            entry = self.bindings[value.id]
            return entry if entry[0] in ("class", "ref") else ("plain",)
        if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
            base = self.bindings.get(value.value.id)
            if base and base[0] == "module": return ("ref", base[1], value.attr)
        return ("plain",)

    def _plain(self, value):
        """A value that provably cannot be a class: text built from text, nothing else."""
        if isinstance(value, ast.Constant):
            return True
        if isinstance(value, ast.Name):
            return self.bindings.get(value.id, ("plain",))[0] == "plain"
        if isinstance(value, (ast.Tuple, ast.List)):
            return all(self._element(one) for one in value.elts)
        return False

    def _texty(self, value):
        """An expression over names and constants: its result is text, never a class.

        If a class stood in one of these operands the module would not import at
        all, so accepting the expression cannot hide a test class.
        """
        if isinstance(value, (ast.Constant, ast.Name)):
            return True
        if isinstance(value, ast.BinOp):
            return self._texty(value.left) and self._texty(value.right)
        if isinstance(value, ast.JoinedStr):
            return all(isinstance(one, ast.Constant)
                       or (isinstance(one, ast.FormattedValue)
                           and self._texty(one.value))
                       for one in value.values)
        return False

    def _element(self, value):
        """One element of a tuple target: a constant, or text built from names."""
        if isinstance(value, (ast.BinOp, ast.JoinedStr)):
            return self._texty(value)
        return isinstance(value, ast.Constant)

    def _unpack(self, target, value, where, line):
        """`a, b = "x", "y"` binds plain names; anything else at a tuple target is refused.

        A tuple of plain values (and text built from them, `BASKET + "::x"`) cannot
        add a test, so the closed list understands it. `B, C = A, A`,
        `A, B = make()` and `A, B = some_module.PAIR` can bind a test class, so all
        three are refused.
        """
        names = []
        for element in target.elts:
            if not isinstance(element, ast.Name):
                _refuse("count_undecidable", where, line,
                        "an assignment outside a function that could add a test")
            names.append(element.id)
        if not (isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(names)):
            _refuse("count_undecidable", where, line,
                    "a tuple target needs a tuple of plain values, not an expression")
        for element in value.elts:
            if not self._element(element):
                _refuse("count_undecidable", where, line,
                        "an assignment outside a function that could add a test")
        for name in names:
            if name == "__dir__":
                _refuse("count_undecidable", where, line, "an assigned __dir__")
            self.bindings[name] = ("plain",)
    def _conditional(self, node, where):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
            live = node.body if node.test.value else getattr(node, "orelse", [])
            self._scope(live or [], where)
            return
        branches = [node.body, getattr(node, "orelse", []) or []]
        for handler in getattr(node, "handlers", []) or []: branches.append(handler.body)
        probes = []
        for branch in branches:
            probe = Module.__new__(Module)
            probe.path, probe.name = self.path, self.name
            probe.bindings, probe.classes, probe.star = {}, [], []
            probe._scope(branch, where)
            probes.append(probe)
        signature = lambda m: (tuple(sorted((n, e[0]) for n, e in m.bindings.items()
                                           if e[0] == "class")), tuple(m.star))
        if any(signature(p) != signature(probes[0]) for p in probes[1:]):
            _refuse("count_undecidable", where, node.lineno,
                    "a conditional whose branches disagree on a class")
        self.bindings.update(probes[0].bindings)
        self.classes.extend(probes[0].classes)
        self.star.extend(s for s in probes[0].star if s not in self.star)
class Reader:
    def __init__(self, root):
        self.root = root
        self.cache = {}
        self._starring = set()
    def module_file(self, name, suite_dir):
        """The file an `import name` reads: the suite's path rule first (its
        directory, its parent, the root, core/), then the one file of the tree
        that carries the name; None when there is none or it is ambiguous."""
        if not name: return None
        parts = name.split(".")
        relative = Path(*parts).with_suffix(".py")
        for base in (suite_dir, suite_dir.parent, self.root, self.root / "core"):
            for candidate in (base / relative, base / Path(*parts) / "__init__.py"):
                if candidate.is_file(): return candidate
        found = [p for p in self.root.rglob("%s.py" % parts[-1])
                 if "__pycache__" not in p.parts and ".git" not in p.parts]
        return found[0] if len(found) == 1 else None
    def module(self, path, name, suite_dir=None):
        key = str(path)
        if key not in self.cache: self.cache[key] = Module(path, name, self, suite_dir)
        return self.cache[key]
    def star_entries(self, module_name, suite_dir):
        """The public bindings a `from <module> import *` brings in."""
        path = self.module_file(module_name, suite_dir)
        if path is None:
            raise Refused("count_undecidable", f"a star import of {module_name!r} that is not a "
                          f"module of this tree")
        if str(path) in self._starring:
            raise Refused("count_undecidable", f"a star import cycle at {module_name!r}")
        self._starring.add(str(path))
        try: target = self.module(path, module_name, suite_dir)
        finally: self._starring.discard(str(path))
        return {name: entry for name, entry in target.bindings.items() if not name.startswith("_")}
    def _known(self, name, where, line):
        head = (name or "").split(".")[0]
        if not (hasattr(builtins, head) or head in sys.builtin_module_names
                or head in sys.stdlib_module_names):
            raise Refused("count_undecidable",
                          f"{where}:{line}: base {name!r} is neither this tree's "
                          f"nor the standard library's")
        return False, None
    def base(self, module, suite_dir, node, where, line):
        """(is_case, klass-or-None) for one base expression."""
        if isinstance(node, ast.Call):
            raise Refused("count_undecidable",
                          f"{where}:{line}: a computed base cannot be decided by "
                          f"reading")
        dotted = _dotted(node) or ""
        if dotted in ("unittest.TestCase", "unittest.IsolatedAsyncioTestCase"): return True, None
        if isinstance(node, ast.Name):
            if node.id in ("TestCase", "IsolatedAsyncioTestCase"): return True, None
            entry = module.bindings.get(node.id)
            if entry is None: return self._known(dotted, where, line)
            if entry[0] == "class": return self._class_case(entry[1], module, suite_dir)
            if entry[0] == "ref": return self._ref(entry[1], entry[2], suite_dir, where, line)
            return False, None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            entry = module.bindings.get(node.value.id)
            if entry is not None and entry[0] == "module":
                return self._ref(entry[1], node.attr, suite_dir, where, line)
            return self._known(dotted, where, line)
        raise Refused("count_undecidable", f"{where}:{line}: a base that is not a name cannot be "
                      f"decided by reading")
    def _ref(self, module_name, attr, suite_dir, where, line):
        path = self.module_file(module_name, suite_dir)
        if path is None: return False, None
        target = self.module(path, module_name, suite_dir)
        entry = target.bindings.get(attr)
        if entry is None: return False, None
        if entry[0] == "class": return self._class_case(entry[1], target, suite_dir)
        if entry[0] == "ref": return self._ref(entry[1], entry[2], suite_dir, where, line)
        return False, None
    def _class_case(self, klass, module, suite_dir):
        for base in klass.bases:
            is_case, other = self.base(module, suite_dir, base, klass.where, klass.node.lineno)
            if is_case: return True, klass
            if other is not None and self._class_case(other, module, suite_dir)[0]:
                return True, klass
        return False, klass
    def mro(self, klass, module, suite_dir, seen=()):
        if id(klass) in seen:
            raise Refused("count_undecidable",
                          f"{klass.where}:{klass.node.lineno}: an inheritance cycle")
        direct = []
        for base in klass.bases:
            _case, other = self.base(module, suite_dir, base, klass.where, klass.node.lineno)
            if other is not None: direct.append(other)
        chains = [self.mro(o, module, suite_dir, seen + (id(klass),)) for o in direct]
        return [klass] + self._merge(chains + [list(direct)])
    @staticmethod
    def _merge(sequences):
        out = []
        sequences = [list(s) for s in sequences if s]
        while sequences:
            for sequence in sequences:
                head = sequence[0]
                if not any(head in s[1:] for s in sequences): break
            else: raise Refused("count_undecidable", "an inconsistent MRO")
            out.append(head)
            sequences = [[x for x in s if x is not head] for s in sequences]
            sequences = [s for s in sequences if s]
        return out
    def tests_of(self, klass, module, suite_dir):
        chain = self.mro(klass, module, suite_dir)
        names = {}
        for item in chain:
            for name, callable_ in item.own.items(): names.setdefault(name, callable_)
        count = sum(1 for callable_ in names.values() if callable_)
        if not count and any(item.run_test for item in chain): return 1
        return count
    def _hazards(self, module, suite_dir):
        for klass in module.classes:
            if not (klass.own or klass.run_test or self._class_case(klass, module, suite_dir)[0]):
                continue
            if klass.hazards:
                line, why = klass.hazards[0]
                _refuse("count_undecidable", klass.where, line, why)
    def suite(self, suite):
        directory = self.root / suite
        if not directory.is_dir(): raise Refused("suite_missing", f"{suite}: no such directory")
        modules = []
        for path in sorted(directory.rglob("%s*.py" % PREFIX)):
            if not _packaged(path, directory): continue
            parts = path.relative_to(directory).with_suffix("").parts
            modules.append(self.module(path, ".".join(parts), directory))
        total = 0
        for module in modules:
            self._hazards(module, directory)
            for name, entry in module.bindings.items():
                target, klass = module, None
                if entry[0] == "class":
                    is_case, klass = self._class_case(entry[1], module, directory)
                elif entry[0] == "ref":
                    is_case, klass = self._ref(entry[1], entry[2], directory, str(module.path), 0)
                    if is_case:
                        target = self.module(self.module_file(entry[1], directory),
                                             entry[1], directory)
                else: continue
                if is_case: total += self.tests_of(klass, target, directory)
            for name, entry in module.bindings.items():
                if entry[0] == "ref":
                    path = self.module_file(entry[1], directory)
                    if path is not None:
                        self._hazards(self.module(path, entry[1], directory), directory)
        return total
def _packaged(path, directory):
    here = path.parent
    while here != directory.parent and here != directory:
        if not (here / "__init__.py").is_file(): return False
        here = here.parent
    return True

def _tests_directories(root):
    found = set()
    for path in root.rglob("%s*.py" % PREFIX):
        if any(part in (".git", "__pycache__", "node_modules", ".venv") for part in path.parts):
            continue
        relative = path.parent.relative_to(root).as_posix()
        if relative.split("/")[-1] in ("tests", "test"): found.add(relative)
    return found
def counts(root):
    """(counts by tests directory, the directories the baseline does not name)."""
    stored = json.loads((root / BASELINE).read_text(encoding="utf-8"))
    found = sorted(_tests_directories(root))
    unlisted = [suite for suite in found if suite not in stored]
    reader = Reader(root)
    return {suite: reader.suite(suite) for suite in found}, unlisted
def _table(now, order):
    rows = ["| %s | %d | %d | %d |" % (suite, now[suite]["ran"],
                                       now[suite]["skipped"], now[suite]["failed"])
            for suite in order]
    rows.append("| **Total** | %d | **%d** | **%d** |" % (
        sum(now[s]["ran"] for s in order), sum(now[s]["skipped"] for s in order),
        sum(now[s]["failed"] for s in order)))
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
    stored = json.loads((root / BASELINE).read_text(encoding="utf-8"))
    try: found, unlisted = counts(root)
    except Refused as exc:
        print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail}, indent=2))
        return 1
    missing = [suite for suite in stored if suite not in found]
    now = {suite: {"ran": found[suite], "skipped": stored[suite].get("skipped", 0),
                   "failed": stored[suite].get("failed", 0)}
           for suite in stored if suite in found}
    if args.check:
        differences = {suite: {"file": stored[suite].get("ran"), "counted": now[suite]["ran"]}
                       for suite in stored if suite in found
                       and now[suite]["ran"] != stored[suite].get("ran")}
        shown = {suite: {"ran": found[suite], "skipped": stored.get(suite, {}).get("skipped", 0),
                         "failed": stored.get(suite, {}).get("failed", 0)}
                 for suite in found}
        result = {"ok": not differences and not unlisted and not missing, "counts": shown}
        if differences: result.update(code="count_changed", differences=differences)
        elif unlisted: result.update(code="suite_unlisted", detail=unlisted)
        elif missing: result.update(code="suite_missing", detail=missing)
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    if unlisted or missing:
        print(json.dumps({"ok": False, "code": "suite_unlisted",
                          "detail": {"unlisted": unlisted, "missing": missing}}, indent=2))
        return 1
    lower = [suite for suite in stored if now[suite]["ran"] < stored[suite].get("ran", 0)]
    if lower and not args.allow_lower.strip():
        print(json.dumps({"ok": False, "code": "count_lower_refused", "lower": lower}, indent=2))
        return 1
    (root / BASELINE).write_text(json.dumps(now, indent=2) + "\n", encoding="utf-8", newline="\n")
    table = root / TABLE
    if table.exists():
        rows = iter(_table(now, list(stored)))
        kept = []
        for line in table.read_text(encoding="utf-8").split("\n"):
            if line.startswith("| **Total**"): kept.append(next(rows))
            elif any(line.startswith("| %s " % suite) for suite in stored): kept.append(next(rows))
            else: kept.append(line)
        table.write_text("\n".join(kept), encoding="utf-8", newline="\n")
    print(json.dumps({"ok": True, "written": now, "lowered": lower,
                      "reason": args.allow_lower}, indent=2))
    return 0
if __name__ == "__main__":
    sys.exit(main())
