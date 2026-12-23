#!/usr/bin/env python3
"""The git half of the sprint A/B compare (plan 4.3 S11-inc, AB-1).

Nothing here judges. `sprint_ab.compare` rebuilds this whole half with these
same functions and refuses a record that disagrees with the repository, so the
functions are the one definition of what the git facts are: the two tree SHAs,
the commit list, first-parent merges and the PR of each, the derived-path list at
the base, changed and deleted test files, file hashes at both revisions.

`declare` writes a step's declaration file from its branch diff, one row per
test whose file changed, was added, or went away.

Python 3.10, standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SHA40 = re.compile(r"^[0-9a-f]{40}$")
HEX = re.compile(r"^[0-9a-f]{8,64}$")
TEST_GLOBS = ("tests/*", "*/tests/*")
BASELINE_GLOB = "docs/baseline/*"
DECL_ROOT = "docs/ab/declarations"
MANIFEST_PATH = "docs/ab/manifest.json"
DERIVED_PATH = "docs/ab/derived.json"
KINDS = ("added", "changed", "dropped", "renamed", "newly_skipped")


class AbRefused(RuntimeError):
    """An input or a record the tool refuses; `code` names why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# ---------------------------------------------------------------------------
# git


def _clean_env() -> Dict[str, str]:
    """No inherited GIT_* variable decides what this tool reads."""
    return {key: value for key, value in os.environ.items()
            if not key.startswith("GIT_") and key not in ("LANG", "LC_ALL")}


def _git(repo, *args: str, timeout: int = 180) -> str:
    try:
        run = subprocess.run(["git", "--no-replace-objects", "-C", str(repo),
                              "-c", "core.quotepath=false", *args],
                             capture_output=True, text=True, timeout=timeout,
                             encoding="utf-8", env=_clean_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise AbRefused("git_failed", f"{type(exc).__name__}") from None
    if run.returncode != 0:
        raise AbRefused("git_failed", "git %s: %s"
                        % (" ".join(args), run.stderr.strip()[:200]))
    return run.stdout


def _rev(repo, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", "%s^{commit}" % ref).strip()


def _tree(repo, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", "%s^{tree}" % ref).strip()


def _revision(repo, base: str, head: str) -> Tuple[str, str]:
    base_sha, head_sha = _rev(repo, base), _rev(repo, head)
    return base_sha, head_sha


def _ls_tree(repo, rev: str) -> Dict[str, str]:
    """Every blob of `rev`, one batch call: {path: blob id}."""
    out = _git(repo, "ls-tree", "-r", "-z", rev)
    blobs = {}
    for entry in out.split("\0"):
        if not entry.strip():
            continue
        meta, _, path = entry.partition("\t")
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            blobs[path] = parts[2]
    return blobs


def _blob_text(repo, rev: str, path: str) -> Optional[str]:
    try:
        return _git(repo, "cat-file", "blob", "%s:%s" % (rev, path))
    except AbRefused:
        return None


def _diff(repo, base: str, head: str, paths: Sequence[str]) -> Dict[str, str]:
    out = _git(repo, "diff", "--no-renames", "--name-status",
               "%s...%s" % (base, head), "--", *paths)
    seen = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            seen[parts[-1].strip()] = parts[0].strip()
    return seen


def _commits(repo, base: str, head: str) -> List[str]:
    return [line.strip() for line in _git(repo, "rev-list",
                                          "%s..%s" % (base, head)).splitlines()
            if line.strip()]


def _parents(repo, sha: str) -> List[str]:
    return _git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


def _first_parent_merges(repo, base: str, head: str) -> List[Dict[str, Any]]:
    merges = []
    for line in _git(repo, "rev-list", "--first-parent", "--merges",
                     "%s..%s" % (base, head)).splitlines():
        sha = line.strip()
        if not sha:
            continue
        parents = _parents(repo, sha)
        if len(parents) < 2:
            continue
        merges.append({"merge_sha": sha, "first_parent": parents[0],
                       "head_sha": parents[1]})
    merges.sort(key=lambda item: len(_commits(repo, item["merge_sha"], head)),
                reverse=True)
    for merge in merges:
        merge["commits"] = _commits(repo, merge["first_parent"], merge["merge_sha"])
    return merges


def _json_at(repo, rev: str, path: str) -> Optional[Any]:
    text = _blob_text(repo, rev, path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        raise AbRefused("json_invalid", f"{path} at {rev[:7]} is not JSON") from None


def _file_at(repo, rev: str, path: str) -> Optional[Dict[str, Any]]:
    blobs = _ls_tree(repo, rev)
    if path not in blobs:
        return None
    text = _blob_text(repo, rev, path)
    return {"sha256": hashlib.sha256((text or "").encode("utf-8")).hexdigest(),
            "blob": blobs[path], "text": text}


def _sha256_file(path) -> Optional[str]:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def folder_diff(left, right) -> Dict[str, str]:
    """{relative path: "same" | "changed" | "missing" | "added"} between folders."""
    def walk(root):
        out = {}
        base = Path(root)
        if not base.is_dir():
            return out
        for path in sorted(base.rglob("*")):
            if path.is_file():
                out[path.relative_to(base).as_posix()] = _sha256_file(path) or ""
        return out
    a, b = walk(left), walk(right)
    out = {}
    for rel in sorted(set(a) | set(b)):
        if rel not in b:
            out[rel] = "missing"
        elif rel not in a:
            out[rel] = "added"
        elif a[rel] != b[rel]:
            out[rel] = "changed"
        else:
            out[rel] = "same"
    return out


_FACTS: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}


def git_facts(repo, base: str, head: str, prs: Sequence[Dict[str, Any]],
              declaration_paths: Sequence[str] = ()) -> Dict[str, Any]:
    """The whole git half, in one place: collect and compare both call this.

    One repository at two revisions has one set of facts, so a second call with
    the same repository, revisions and PR list reuses the first: a suite that
    compares thirty records runs git fifteen times, not four hundred and fifty.
    The CLI runs one command per process, so this never outlives a repository
    change; `facts_cache_clear()` is there for a long-lived caller that makes one.
    """
    cache_key = (str(repo), str(base), str(head),
                 json.dumps([pr.get("number") if isinstance(pr, dict) else pr
                             for pr in prs or []], sort_keys=True))
    cached = _FACTS.get(cache_key)
    if cached is not None:
        return json.loads(json.dumps(cached))
    base_sha, head_sha = _revision(repo, base, head)
    base_tree, head_tree = _tree(repo, base_sha), _tree(repo, head_sha)
    commits = _commits(repo, base_sha, head_sha)
    if not commits:
        raise AbRefused("empty_range", f"{base[:7]}..{head[:7]} holds no commit")
    merges = _first_parent_merges(repo, base_sha, head_sha)
    by_merge = {}
    for pr in prs or []:
        if isinstance(pr, dict):
            key = pr.get("merge_commit_sha") or pr.get("merge_sha")
            if key:
                by_merge[key] = pr
    for merge in merges:
        pr = by_merge.get(merge["merge_sha"])
        merge["pr"] = pr.get("number") if pr else None
    attributed = {}
    for merge in merges:
        attributed[merge["merge_sha"]] = {"kind": "merge", "pr": merge["pr"]}
        for commit in merge["commits"]:
            attributed[commit] = {"kind": "pr", "pr": merge["pr"],
                                  "merge_sha": merge["merge_sha"]}
    derived = _json_at(repo, base_sha, DERIVED_PATH) or {}
    if not isinstance(derived, dict):
        raise AbRefused("derived_invalid", "not an object")
    paths = derived.get("paths")
    if paths is None:
        paths = []
    if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
        raise AbRefused("derived_invalid", "paths is not a list of paths")
    for commit in commits:
        if commit in attributed:
            continue
        parents = _parents(repo, commit)
        changed = _diff(repo, parents[0], commit, ["."]) if parents else {}
        if changed and set(changed) <= set(paths):
            attributed[commit] = {"kind": "out_of_merge", "files": sorted(changed)}
        else:
            attributed[commit] = {"kind": "unattributed",
                                  "files": sorted(changed)}
    pinned = _diff(repo, base_sha, head_sha, list(TEST_GLOBS) + [BASELINE_GLOB])
    test_changed = sorted(p for p, s in pinned.items()
                          if s in ("M", "A") and not p.startswith("docs/"))
    test_deleted = sorted(p for p, s in pinned.items()
                          if s == "D" and not p.startswith("docs/"))
    baseline_files = sorted(p for p, s in pinned.items()
                            if s in ("M", "A", "D") and p.startswith("docs/"))
    facts = {"base_sha": base_sha, "base_tree_sha": base_tree,
            "frozen_head": head_sha, "head_tree_sha": head_tree,
            "commits": commits, "first_parent_merges": merges,
            "attribution": attributed, "derived": {"paths": list(paths)},
            "changed_test_files": test_changed,
            "deleted_test_files": test_deleted,
            "baseline_files": baseline_files,
            "files": {"base": _ls_tree(repo, base_sha),
                      "head": _ls_tree(repo, head_sha)}}
    _FACTS[cache_key] = facts
    return json.loads(json.dumps(facts))


def facts_cache_clear() -> None:
    """Forget every cached fact; a long-lived caller calls this after a change."""
    _FACTS.clear()
    _BASELINES.clear()


_BASELINES: Dict[Tuple[str, str], Dict[str, int]] = {}


def _resolved(repo, rev: str) -> str:
    """A sha is its own answer: no process for a value we already hold."""
    return rev if SHA40.match(str(rev)) else _rev(repo, rev)


def baseline_counts(repo, rev: str) -> Dict[str, int]:
    cached = _BASELINES.get((str(repo), _resolved(repo, rev)))
    if cached is not None:
        return dict(cached)
    data = _json_at(repo, rev, "docs/baseline/baseline.json")
    if data is None:
        raise AbRefused("baseline_missing", f"docs/baseline/baseline.json at {rev[:7]}")
    if not isinstance(data, dict):
        raise AbRefused("baseline_invalid", "not an object")
    out = {}
    for suite, value in data.items():
        if isinstance(value, dict) and isinstance(value.get("ran"), int):
            out[suite] = value["ran"]
    key = (str(repo), _resolved(repo, rev))
    _BASELINES[key] = out
    return dict(out)


def manifest_of(repo, base: str, head: str) -> Dict[str, Any]:
    found = _file_at(repo, base, MANIFEST_PATH)
    source = "base"
    if found is None:
        found = _file_at(repo, head, MANIFEST_PATH)
        source = "head"
    if found is None:
        raise AbRefused("manifest_missing", MANIFEST_PATH)
    try:
        data = json.loads(found["text"] or "{}")
    except ValueError:
        raise AbRefused("manifest_invalid", "not JSON") from None
    suites = data.get("suites") if isinstance(data, dict) else None
    if not isinstance(suites, list) or not suites:
        raise AbRefused("manifest_invalid", "suites is not a list")
    outputs = data.get("outputs")
    if outputs is not None and (not isinstance(outputs, list)
                                or not all(isinstance(one, str) and one
                                           for one in outputs)):
        raise AbRefused("manifest_invalid", "outputs is not a list of paths")
    workflows = data.get("workflows")
    if workflows is not None and (not isinstance(workflows, list)
                                  or not all(isinstance(one, str) and one
                                             for one in workflows)):
        raise AbRefused("manifest_invalid", "workflows is not a list of names")
    manifest = {"source": source, "path": MANIFEST_PATH, "sha256": found["sha256"],
                "blob": found["blob"], "suites": [str(s) for s in suites],
                "outputs": list(outputs or []),
                "workflows": list(workflows or []),
                "commands": data.get("commands") or [],
                "environment": data.get("environment") or {}}
    return manifest


def declarations_of(repo, head: str, prs: Sequence[Dict[str, Any]],
                    blobs: Dict[str, str],
                    merges: Sequence[Dict[str, Any]] = ()) -> List[Dict[str, Any]]:
    """The declaration files of the step PRs, and whether each is pre-registered.

    Pre-registered: the file was added by a commit of the PR's own branch and no
    commit after that PR's merge touched it. Anything else came later and is late.
    """
    by_pr = {merge.get("pr"): merge for merge in merges if merge.get("pr") is not None}
    out = []
    for pr in prs or []:
        number = pr.get("number")
        path = "%s/%s.json" % (DECL_ROOT, number)
        if path not in blobs:
            out.append({"pr": number, "path": path, "registered": "absent",
                        "entries": []})
            continue
        data = _json_at(repo, head, path)
        entries = []
        for row in data if isinstance(data, list) else []:
            if isinstance(row, dict) and row.get("kind") == "renamed":
                if not (isinstance(row.get("from"), str)
                        and isinstance(row.get("to"), str)):
                    raise AbRefused("declaration_invalid",
                                    f"{path}: a rename needs from and to")
                entries.append({"test": row["to"], "from": row["from"],
                                "kind": "renamed"})
                continue
            if not isinstance(row, dict) or not isinstance(row.get("test"), str):
                raise AbRefused("declaration_invalid", f"{path}: a row has no test")
            if row.get("kind") not in KINDS:
                raise AbRefused("declaration_invalid",
                                f"{path}: kind {row.get('kind')!r}")
            entries.append({"test": row["test"], "kind": row["kind"]})
        added = [line.strip() for line in _git(
            repo, "log", "--diff-filter=A", "--format=%H", head, "--", path,
            "--").splitlines() if line.strip()]
        first = added[-1] if added else ""
        merge = by_pr.get(number) or {}
        own = set(merge.get("commits") or [])
        later = [line.strip() for line in _git(
            repo, "log", "--format=%H",
            "%s..%s" % (merge.get("merge_sha") or head, head), "--", path,
            "--").splitlines() if line.strip()] if merge else []
        registered = ("preregistered"
                      if merge and (first == merge.get("merge_sha") or first in own)
                      and not later else "late")
        out.append({"pr": number, "path": path, "registered": registered,
                    "introduced_by": first, "entries": entries})
    return out


def test_ids(repo, rev: str, path: str) -> List[str]:
    """Every `file::Class.test` of one test file at one revision, from its source."""
    text = _blob_text(repo, rev, path)
    if text is None:
        raise AbRefused("test_file_missing", f"{path} at {rev[:7]}")
    names, owner = [], ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("class ") and "(" in stripped:
            owner = stripped[len("class "):].split("(", 1)[0].strip()
        elif stripped.startswith("def test_") and line.startswith((" ", "	")):
            method = stripped[len("def "):].split("(", 1)[0].strip()
            names.append("%s::%s.%s" % (path, owner, method))
    return names


def declaration_rows(repo, base: str, head: str) -> List[Dict[str, str]]:
    """What a branch changed among the tests: the rows of its declaration file."""
    base_sha, head_sha = _revision(repo, base, head)
    before, after = _ls_tree(repo, base_sha), _ls_tree(repo, head_sha)
    rows: List[Dict[str, str]] = []
    for path in sorted(set(before) | set(after)):
        if not (path.endswith(".py") and "/tests/" in path):
            continue
        if path not in before:
            rows.append({"test": path, "kind": "added"})
        elif path not in after:
            rows.extend({"test": name, "kind": "dropped"}
                        for name in test_ids(repo, base_sha, path))
        elif before[path] != after[path]:
            old = set(test_ids(repo, base_sha, path))
            new = set(test_ids(repo, head_sha, path))
            rows.extend({"test": name, "kind": "changed"} for name in sorted(old & new))
            rows.extend({"test": name, "kind": "added"} for name in sorted(new - old))
            rows.extend({"test": name, "kind": "dropped"} for name in sorted(old - new))
    return rows


def declare(repo, base: str, head: str, pr, write: bool = False) -> Dict[str, Any]:
    """The declaration file of one step PR, from its diff against the base."""
    rows = declaration_rows(repo, base, head)
    path = "%s/%s.json" % (DECL_ROOT, pr)
    target = Path(repo) / path
    if write:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(rows, indent=2) + chr(10), encoding="utf-8")
    return {"pr": pr, "path": path, "written": bool(write), "rows": rows}
