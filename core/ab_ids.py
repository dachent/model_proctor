#!/usr/bin/env python3
"""The test ids unittest collects, read with `ast`, never imported (G3, B5).

A file's own classes are read with their bases; a base is a TestCase when it is
one of unittest's, when it is a class of the same module, or when it is imported
from another module of the same tests folder (one level of imports is followed,
as `scripts/count_tests.py` does) — and then its methods are collected by C3
order, so a test defined in a mixin is a test of every case below it. A class
name inside a string is not a class: `ast` never sees it, and a file that is not
readable Python (a byte string, a null byte) has no ids at all. The **last**
binding of a name in a class body decides: `test_light = None` (or another
constant) takes the name away, for the class and for its subclasses, and a later
`def` brings it back; an alias, a call or a wrapped test is a test.

The modules are read through a `load` function, so a caller with a tree in front
of it (the per-step facts, `declare`) reads that tree's own files and never the
working folder's: a mixin of an older revision is that revision's mixin. A caller
with a folder passes `root` and gets the folder's files.

`analyse` is the one reader: `test_ids` is its ids, and the per-step facts take
both the ids and the modules each class inherits from.

Python 3.10, standard library only.
"""
from __future__ import annotations

import ast
import os
from typing import Callable, Dict, List, Optional, Tuple

CASE_BASES = ("TestCase", "IsolatedAsyncioTestCase", "FunctionTestCase")
CASE_MODULES = ("unittest", "unittest.case")
METACLASSES = ("type", "ABCMeta")


class Module:
    """One module's top-level classes, their bases, their imports and star imports."""

    def __init__(self, path: str, text: str):
        self.path = path
        self.classes: Dict[str, Dict[str, object]] = {}
        self.star: List[str] = []
        self.modules: Dict[str, str] = {}
        self.at_top: Dict[str, Tuple[str, str]] = {}
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            # a file that is not Python has no ids; a null byte is ValueError
            return
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.modules[alias.asname or alias.name.split(".")[0]] = \
                        alias.name
            if isinstance(node, ast.ImportFrom):
                if any(alias.name == "*" for alias in node.names):
                    self.star.append(node.module or "")
                for alias in node.names:
                    if alias.name != "*":
                        self.at_top[alias.asname or alias.name] = (
                            node.module or "", alias.name)
            if not isinstance(node, ast.ClassDef):
                continue
            bases = []
            for base in node.bases:
                if isinstance(base, ast.Name):
                    bases.append((base.id, None))
                elif isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name):
                    bases.append((base.attr, base.value.id))
            module_of = {}
            for statement in node.body:
                if isinstance(statement, ast.ImportFrom):
                    for alias in statement.names:
                        module_of[alias.asname or alias.name] = (
                            statement.module or "", alias.name)
            own, removed = _bindings(node)
            module_of = dict(self.at_top, **module_of)
            self.classes[node.name] = {"bases": bases, "own": own,
                                       "from": module_of, "removed": removed}


def _bindings(node) -> Tuple[List[str], set]:
    """(the names a class body leaves bound, the ones bound to a constant).

    The **last** binding of a name decides, as the class object does: a later
    `def` brings a name back, and a constant (`test_light = None`, `= 3`) takes
    it away — for this class and for every subclass that does not bind it
    again. Any other value is an alias, a call or a wrapped test: the name is
    bound to something unittest collects as a test, so it stays.
    """
    order, last = [], {}
    for statement in node.body:
        names, tag = [], ""
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names, tag = [statement.name], "def"
        elif isinstance(statement, ast.Assign):
            names = [target.id for target in statement.targets
                     if isinstance(target, ast.Name)]
            tag = "constant" if isinstance(statement.value, ast.Constant) else "value"
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None \
                and isinstance(statement.target, ast.Name):
            names = [statement.target.id]
            tag = "constant" if isinstance(statement.value, ast.Constant) else "value"
        for name in names:
            if name not in last:
                order.append(name)
            last[name] = tag
    return ([name for name in order if last[name] != "constant"],
            {name for name in last if last[name] == "constant"})



def _folder_loader(root: str) -> Callable[[str], Optional[str]]:
    """A loader over one working folder; the same files `open` would see."""
    base = root.rstrip("/")

    def load(path: str) -> Optional[str]:
        full = (base + "/" + path) if base else path
        try:
            with open(full, encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError:
            return None
    return load


_PARSED: Dict[Tuple[str, str], Module] = {}


def _parsed(path: str, text: str) -> Module:
    """One file's parse, once per (path, content): another revision is other content."""
    key = (path, text)
    found = _PARSED.get(key)
    if found is None:
        if len(_PARSED) > 20000:
            _PARSED.clear()
        found = _PARSED[key] = Module(path, text)
    return found


class _Reader:
    """One analysis: the modules of one file in one tree, and a small cache."""

    def __init__(self, text: str, path: str, load: Callable[[str], Optional[str]]):
        self.load = load
        self.cache: Dict[str, Module] = {}
        self.module = _parsed(path, text)
        self.cache[path] = self.module

    def module_of(self, path: str) -> Module:
        if path not in self.cache:
            text = self.load(path)
            self.cache[path] = _parsed(path, text if text is not None else "")
        return self.cache[path]

    def sibling(self, module: str) -> str:
        """The file of a module of the same tree: same folder, an ancestor, or the root."""
        owner = self.module.path
        directory = owner.rsplit("/", 1)[0] if "/" in owner else ""
        stem = module.replace(".", "/")
        parts = directory.split("/") if directory else []
        folders = ["/".join(parts[:n]) for n in range(len(parts), -1, -1)]
        seen = []
        for folder in folders:
            for candidate in ("%s.py" % stem, "%s/__init__.py" % stem):
                relative = (folder + "/" + candidate) if folder else candidate
                if relative not in seen:
                    seen.append(relative)
        for relative in seen:
            if self.load(relative) is not None:
                return relative
        return ""

    def sources(self, base: str, owner, info) -> List[Tuple[str, str]]:
        """The (module file, class name) places a base name may come from."""
        out: List[Tuple[str, str]] = []
        if owner is not None:
            named = self.module.modules.get(owner)
            if named:
                source = self.sibling(named)
                if source:
                    out.append((source, base))
            return out
        origin = info["from"].get(base)
        if origin is not None:
            source = self.sibling(origin[0])
            if source:
                out.append((source, origin[1]))
        elif base not in self.module.classes:
            for star in self.module.star:
                source = self.sibling(star)
                if source:
                    out.append((source, base))
        return out

    def is_case(self, name: str, module: Module, seen=()) -> bool:
        # a cycle is a class that reaches itself; the guard is per (file, class),
        # because one class may inherit from a class of the same name in another
        # file (the base is the file's own, not this one's)
        if (module.path, name) in seen:
            return False
        info = module.classes.get(name)
        if info is None:
            return False
        here = seen + ((module.path, name),)
        for base, owner in info["bases"]:                     # type: ignore[union-attr]
            if base in CASE_BASES:
                return True
            if owner in CASE_MODULES:
                continue
            if owner is None and base in module.classes:
                if self.is_case(base, module, here):
                    return True
                continue
            for source, target in self.sources(base, owner, info):
                other = self.module_of(source)
                if self.is_case(target, other, here):
                    return True
                if target in other.classes:
                    continue
        return False

    def methods(self, name: str, module: Module, seen=()) -> List[str]:
        if (module.path, name) in seen:
            return []
        info = module.classes.get(name)
        if info is None:
            return []
        here = seen + ((module.path, name),)
        out: List[str] = []
        for base, owner in reversed(info["bases"]):           # type: ignore[union-attr]
            if owner in CASE_MODULES:
                continue
            rows: List[str] = []
            if owner is None and base in module.classes:
                rows = self.methods(base, module, here)
            else:
                for source, target in self.sources(base, owner, info):
                    rows = self.methods(target, self.module_of(source), here)
            for one in rows:
                if one not in out:
                    out.append(one)
        for one in info["removed"]:                           # type: ignore[union-attr]
            if one in out:
                out.remove(one)
        for one in info["own"]:                               # type: ignore[union-attr]
            if one not in out:
                out.append(one)
        return out

    def bases_modules(self, name: str, module: Module, seen=()) -> List[str]:
        """The module files the bases of one class come from, in the order met."""
        if (module.path, name) in seen:
            return []
        info = module.classes.get(name)
        if info is None:
            return []
        here = seen + ((module.path, name),)
        out: List[str] = []
        for base, owner in reversed(info["bases"]):           # type: ignore[union-attr]
            if owner in CASE_MODULES:
                continue
            rows: List[str] = []
            if owner is None and base in module.classes:
                rows = self.bases_modules(base, module, here)
            else:
                for source, target in self.sources(base, owner, info):
                    rows = [source] + self.bases_modules(
                        target, self.module_of(source), here)
            for one in rows:
                if one not in out:
                    out.append(one)
        return out


def analyse(text: str, path: str, root: str = "",
            load: Optional[Callable[[str], Optional[str]]] = None
            ) -> Tuple[List[str], Dict[str, List[str]]]:
    """(every id unittest would collect from this file, {class: modules it inherits from})."""
    reader = _Reader(text, path, load if load is not None else _folder_loader(root))
    rows: List[str] = []
    modules: Dict[str, List[str]] = {}
    for name in reader.module.classes:
        if not reader.is_case(name, reader.module):
            continue
        modules[name] = reader.bases_modules(name, reader.module)
        methods = reader.methods(name, reader.module)
        wanted = [one for one in methods if one.startswith("test")]
        if not wanted and "runTest" in methods:
            wanted = ["runTest"]      # a TestCase with only runTest still runs
        for method in wanted:
            rows.append("%s::%s.%s" % (path, name, method))
    return rows, modules


def test_ids(text: str, path: str, root: str = "",
             load: Optional[Callable[[str], Optional[str]]] = None) -> List[str]:
    """Every `file::Class.test` unittest would collect from this file."""
    return analyse(text, path, root, load)[0]
