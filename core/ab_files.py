#!/usr/bin/env python3
"""The two file helpers the compare needs: reading JSON evidence, and the planted check.

`_load` reads one JSON input and refuses by the code its caller names (the caller
owns the vocabulary, so this module raises no code of its own). `files_under`
hashes one folder. `plant` copies A's outputs folder once and changes each path
of the manifest in turn: the same `compare_arms` that judges the sprint must name
exactly that path, or the check is untried.

Python 3.10, standard library only.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

from ab_git import AbRefused


def _load(path, code: str, what: str) -> Any:
    file = Path(path)
    if not file.is_file():
        raise AbRefused(code, "%s: %s does not exist" % (what, file))
    try:
        return json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise AbRefused(code, "%s: %s: %s" % (what, file, type(exc).__name__)) from None


def sha256_file(path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def files_under(folder) -> Dict[str, str]:
    """Every file under a folder, by relative path, with its sha256."""
    out: Dict[str, str] = {}
    base = Path(folder)
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if path.is_file():
            out[path.relative_to(base).as_posix()] = sha256_file(path)
    return out


def plant(arm: Dict[str, Any], outputs: Sequence[str], work: Path,
          compare) -> Tuple[bool, List[str]]:
    """One real copy of A's outputs; each path changed in turn must be named."""
    folder = Path(arm.get("folder") or "")
    paths = sorted(outputs)
    if not folder.is_dir() or not paths:
        return True, paths
    copy = work / "planted"
    shutil.copytree(folder, copy)
    untried: List[str] = []
    for rel in paths:
        target = copy / rel
        if not target.is_file():
            untried.append(rel)
            continue
        original = target.read_bytes()
        try:
            target.write_bytes(original + b"\nplanted\n")
            seen = compare({"outputs": arm.get("outputs") or {}},
                           {"outputs": files_under(copy)}, paths)
            if set(seen) != {rel}:
                untried.append(rel)
        finally:
            target.write_bytes(original)
    return (not untried), untried
