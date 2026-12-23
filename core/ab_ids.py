#!/usr/bin/env python3
"""The test ids unittest collects, read with `ast`, never imported (G3, B5).

A file's own classes are read with their bases; a base is a TestCase when it is
one of unittest's, when it is a class of the same module, or when it is imported
from another module of the same tests folder (one level of imports is followed,
as `scripts/count_tests.py` does) — and then its methods are collected by C3
order, so a test defined in a mixin is a test of every case below it. A class
name inside a string is not a class: `ast` never sees it.

`test_ids` is the one reader: `declare`, the per-step change sets and the
counts all use it, and `core/tests/test_ab_steps.py` compares its answer with
`scripts/count_tests.py` on the real trees (difference 0).

Python 3.10, standard library only.
"""
from __future__ import annotations

import ast
from typing import Dict, List, Optional, Sequence, Tuple

CASE_BASES = ("TestCase", "IsolatedAsyncioTestCase", "FunctionTestCase")
CASE_MODULES = ("unittest", "unittest.case")
METACLASSES = ("type", "ABCMeta")


class Module:
    """One module's top-level classes, their bases, their imports and star imports."""

    def __init__(self, path: str, text: str, root: str = ""):
        self.path = path
        self.root = root
        self.classes: Dict[str, Dict[str, object]] = {}
        self.star: List[str] = []
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return
        self.at_top = {}
        self.modules = {}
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
            own = [inner.name for inner in node.body
                   if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and inner.name.startswith("test_")]
            module_of = dict(getattr(self, "at_top", {}), **module_of)
            self.classes[node.name] = {"bases": bases, "own": own,
                                       "from": module_of}


def _module_of(path: str, cache: Dict[str, Module], root: str = "") -> Module:
    if path not in cache:
        full = (root.rstrip("/") + "/" + path) if root else path
        try:
            with open(full, encoding="utf-8", errors="replace") as handle:
                cache[path] = Module(path, handle.read(), root)
        except OSError:
            cache[path] = Module(path, "", root)
    return cache[path]


def _sibling(path: str, module: str, root: str = "") -> str:
    """The file of a sibling module of the same folder, or "" (one level only)."""
    import os

    directory = path.rsplit("/", 1)[0] if "/" in path else ""
    stem = module.replace(".", "/")
    for candidate in ("%s.py" % stem, "%s/__init__.py" % stem):
        relative = (directory + "/" + candidate) if directory else candidate
        full = (root.rstrip("/") + "/" + relative) if root else relative
        if os.path.isfile(full):
            return relative
    return ""


def _sources(module: Module, base: str, owner, info) -> List[Tuple[str, str]]:
    """The (module file, class name) places a base name may come from."""
    out: List[Tuple[str, str]] = []
    if owner is not None:
        named = module.modules.get(owner)
        if named:
            source = _sibling(module.path, named, module.root)
            if source:
                out.append((source, base))
        return out
    if owner is None:
        origin = info["from"].get(base)
        if origin is not None:
            source = _sibling(module.path, origin[0], module.root)
            if source:
                out.append((source, origin[1]))
        elif base not in module.classes:
            for star in module.star:
                source = _sibling(module.path, star, module.root)
                if source:
                    out.append((source, base))
    return out


def _is_case(name: str, module: Module, folder: str, cache, seen=()) -> bool:
    if name in seen:
        return False
    info = module.classes.get(name)
    if info is None:
        return False
    for base, owner in info["bases"]:                     # type: ignore[union-attr]
        if base in CASE_BASES:
            return True
        if owner in CASE_MODULES:
            continue
        if owner is None and base in module.classes:
            if _is_case(base, module, folder, cache, seen + (name,)):
                return True
            continue
        for source, target in _sources(module, base, owner, info):
            other = _module_of(source, cache, module.root)
            if _is_case(target, other, folder, cache, seen + (name,)):
                return True
            if target in other.classes:
                continue
    return False


def _methods(name: str, module: Module, folder: str, cache,
             seen=()) -> List[str]:
    if name in seen:
        return []
    info = module.classes.get(name)
    if info is None:
        return []
    out: List[str] = []
    for base, owner in reversed(info["bases"]):           # type: ignore[union-attr]
        if owner in CASE_MODULES:
            continue
        rows: List[str] = []
        if owner is None and base in module.classes:
            rows = _methods(base, module, folder, cache, seen + (name,))
        else:
            for source, target in _sources(module, base, owner, info):
                rows = _methods(target, _module_of(source, cache, module.root), folder,
                                cache, seen + (name,))
        for one in rows:
            if one not in out:
                out.append(one)
    for one in info["own"]:                               # type: ignore[union-attr]
        if one not in out:
            out.append(one)
    return out


def test_ids(text: str, path: str, root: str = "",
             cache: Optional[Dict[str, Module]] = None) -> List[str]:
    """Every `file::Class.test` unittest would collect from this file."""
    cache = {} if cache is None else cache
    module = Module(path, text, root)
    cache[path] = module
    folder = root
    rows: List[str] = []
    for name in module.classes:
        if not _is_case(name, module, folder, cache):
            continue
        for method in _methods(name, module, folder, cache):
            rows.append("%s::%s.%s" % (path, name, method))
    return rows
