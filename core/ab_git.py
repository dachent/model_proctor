#!/usr/bin/env python3
"""The git half of the sprint A/B compare (plan 4.3 S11-inc, AB-1).

Nothing here judges. `sprint_ab.collect` is the one reader of the repository,
and this module is its only door to git: **one** `git cat-file --batch` process
per read, asked for objects and refs and nothing else, plus the code that turns
those objects into the facts (two tree listings, the commit graph, the per-commit
changes, the pinned check's two lists). A merge base — what an intake of main is
measured from — comes from one bounded `git merge-base --all`, so a criss-cross
history answers with all its bases and never with a guess.

The batch protocol is line based, so every name this module asks for is a full
object id or a ref that has been checked for `\\n`, `\\r` and NUL: a line break in
a file name never becomes a line break in the protocol, and file names are only
ever read out of the tree objects themselves (`<mode> <name>\\0<20-byte id>`).
The process carries a time limit and is killed when an answer does not fit the
protocol, so a broken repository is a refusal, never a hang.

`--no-replace-objects` and a cleaned environment mean no `refs/replace` entry and
no inherited `GIT_*` variable decides what the tool reads.

`declare` writes a step's declaration file from git alone: added, changed,
dropped and renamed files under the tests folders, and the test ids that went
away or appeared inside a changed file. A move is recognised when the file's
content is identical; a move with edits is a drop plus an add, which is still a
true account of the diff. It cannot see skips and says so.

Python 3.10, standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
from pathlib import Path

import ab_ids
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SHA40 = re.compile(r"^[0-9a-f]{40}$")
HEX = re.compile(r"^[0-9a-f]{8,64}$")
MANIFEST_PATH = "docs/ab/manifest.json"
DERIVED_PATH = "docs/ab/derived.json"
BASELINE_PATH = "docs/baseline/baseline.json"
DECL_ROOT = "docs/ab/declarations"
BASELINE_GLOB = "docs/baseline/"
BATCH_TIMEOUT_S = 180
TREE_MODE = "40000"


class AbRefused(RuntimeError):
    """An input or a record the tool refuses; `code` names why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _clean_env() -> Dict[str, str]:
    """No inherited GIT_* variable, no locale, decides what this tool reads."""
    return {key: value for key, value in os.environ.items()
            if not key.startswith("GIT_") and key not in ("LANG", "LC_ALL")}


def text_of(data: bytes) -> str:
    """git's bytes as text, never a crash: an undecodable byte is replaced."""
    return data.decode("utf-8", "replace")


def _name(value) -> str:
    """A ref or id safe to put on one line of the batch protocol."""
    name = str(value)
    if not name or any(one in name for one in ("\n", "\r", "\0")):
        raise AbRefused("spec_invalid", "a ref holds a line break: refused by name")
    return name


_CONTENT: Dict[Tuple[str, str], Tuple[str, bytes]] = {}
_FLAT: Dict[Tuple[str, str], Dict[str, str]] = {}


class Objects:
    """One repository, one process: every object read, resolved and parsed here.

    `get_many` puts every request of a round on the one pipe before reading any
    answer, so a scene pays a few round trips, not one per object. Objects and
    flat listings are immutable, so the module keeps them by (repository, id):
    the collect a compare rebuilds, and a second command in the same process,
    read nothing twice.
    """

    def __init__(self, path):
        self.path = str(path)
        self._process = None
        self._timer = None
        self._cache: Dict[str, Tuple[str, bytes]] = _CONTENT
        self._flat: Dict[str, Dict[str, str]] = {}

    # -- the process -------------------------------------------------------
    def _start(self) -> None:
        try:
            self._process = subprocess.Popen(
                ["git", "--no-replace-objects", "-C", self.path, "cat-file", "--batch"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=_clean_env())
        except OSError as exc:
            raise AbRefused("git_failed", "cat-file: %s" % type(exc).__name__) from None
        self._timer = threading.Timer(BATCH_TIMEOUT_S, self._kill)
        self._timer.daemon = True
        self._timer.start()

    def _kill(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass

    def _key(self, oid: str) -> Tuple[str, str]:
        return (self.path, oid)

    def get(self, name) -> Optional[Tuple[str, str, bytes]]:
        """(object id, type, content) for a ref or a full id; None when absent."""
        key = _name(name)
        return self.get_many([key])[key]

    def get_many(self, names: Sequence[str]) -> Dict[str, Any]:
        """Every answer of one round; missing names map to None."""
        out: Dict[str, Any] = {}
        wanted = []
        for name in names:
            key = _name(name)
            if SHA40.match(key) and self._key(key) in self._cache:
                kind, data = self._cache[self._key(key)]
                out[key] = (key, kind, data)
            elif key not in out:
                wanted.append(key)
        if wanted:
            for start in range(0, len(wanted), 100):
                out.update(self._round(wanted[start:start + 100]))
        return out

    def _round(self, wanted: Sequence[str]) -> Dict[str, Any]:
        if self._process is None:
            self._start()
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(BATCH_TIMEOUT_S, self._kill)
        self._timer.daemon = True
        self._timer.start()
        out: Dict[str, Any] = {}
        try:
            self._process.stdin.write(b"".join(
                one.encode("utf-8", "surrogateescape") + b"\n" for one in wanted))
            self._process.stdin.flush()
            for key in wanted:
                header = self._process.stdout.readline()
                if not header:
                    raise AbRefused("git_failed", "cat-file answered nothing for %r" % key)
                parts = header.split()
                if len(parts) == 2 and parts[1] == b"missing":
                    out[key] = None
                    continue
                if len(parts) != 3:
                    raise AbRefused("git_failed", "cat-file answered out of step for %r" % key)
                oid = parts[0].decode("ascii", "replace")
                kind = parts[1].decode("ascii", "replace")
                size = int(parts[2])
                data = self._process.stdout.read(size)
                self._process.stdout.read(1)
                if len(data) != size:
                    raise AbRefused("git_failed", "cat-file answered short for %r" % key)
                self._cache[self._key(oid)] = (kind, data)
                out[key] = (oid, kind, data)
            return out
        except (OSError, ValueError) as exc:
            raise AbRefused("git_failed", "cat-file: %s" % type(exc).__name__) from None

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=10)
        except (OSError, subprocess.SubprocessError):
            self._kill()
        try:
            process.stdout.close()
        except OSError:
            pass

    # -- commits and trees -------------------------------------------------
    def commit(self, ref) -> Dict[str, Any]:
        """{sha, tree, parents} for a commit or a ref that names one."""
        key = str(ref)
        cached = self._cache.get(self._key(key))
        if SHA40.match(key) and cached is not None and cached[0] == "commit":
            return self._commit_of(key, cached[1])
        found = self.get("%s^{commit}" % _name(ref))
        if found is None or found[1] != "commit":
            raise AbRefused("git_failed", "%r is not a commit" % (ref,))
        return self._commit_of(found[0], found[2])

    def _commit_of(self, sha: str, data: bytes) -> Dict[str, Any]:
        tree, parents = "", []
        for line in data.split(b"\n"):
            if not line:
                break
            if line.startswith(b"tree "):
                tree = line[5:].decode("ascii")
            elif line.startswith(b"parent "):
                parents.append(line[7:].decode("ascii"))
        if not SHA40.match(tree):
            raise AbRefused("git_failed", "the commit %s names no tree" % sha)
        return {"sha": sha, "tree": tree, "parents": parents}

    def listing(self, tree_sha: str) -> List[Tuple[str, bytes, str]]:
        """[(mode, name, object id)] of one tree object, in its own order."""
        found = self.get(tree_sha if SHA40.match(str(tree_sha)) else str(tree_sha))
        if found is None or found[1] != "tree":
            raise AbRefused("git_failed", "%s is not a tree" % tree_sha)
        return self._entries(found[2])

    def walk(self, start) -> Dict[str, Dict[str, Any]]:
        """Every commit reachable from `start`, a frontier per round on the one pipe.

        A short history needs a handful of rounds and no second process; a deep
        one is cheaper from `git rev-list --parents` in one go.
        """
        key = _name(start)
        graph: Dict[str, Dict[str, Any]] = {}
        frontier, depth = [key], 0
        while frontier and depth < 40:
            found = self.get_many(sorted(set(frontier)))
            below = []
            for sha in sorted(set(frontier)):
                if sha in graph:
                    continue
                item = found.get(sha)
                if item is None or item[1] != "commit":
                    raise AbRefused("git_failed", "%s is not a commit" % sha[:7])
                graph[sha] = self._commit_of(sha, item[2])
                below.extend(parent for parent in graph[sha]["parents"]
                             if parent not in graph)
            frontier = below
            depth += 1
        if not frontier:
            return graph
        try:
            run = subprocess.run(
                ["git", "--no-replace-objects", "-C", self.path, "rev-list",
                 "--parents", key], capture_output=True, env=_clean_env(),
                timeout=BATCH_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            raise AbRefused("git_failed", "rev-list: %s" % type(exc).__name__) from None
        if run.returncode:
            raise AbRefused("git_failed", "rev-list %s: %s"
                            % (key[:7], run.stderr[-200:].decode("utf-8", "replace")))
        shas = [line.split()[0].decode("ascii", "replace")
                for line in run.stdout.splitlines() if line.strip()]
        found = self.get_many(sorted(set(shas) - set(graph)))
        for sha in shas:
            if sha in graph:
                continue
            item = found.get(sha)
            if item is None or item[1] != "commit":
                raise AbRefused("git_failed", "%s is not a commit" % sha[:7])
            graph[sha] = self._commit_of(sha, item[2])
        return graph

    def merge_bases(self, first: str, second: str) -> List[str]:
        """Every merge base of two commits, in git's own answer (rule 5).

        One bounded `git merge-base --all`, so a criss-cross history gives its
        bases and an unrelated pair gives none; a broken repository is a refusal.
        """
        try:
            run = subprocess.run(
                ["git", "--no-replace-objects", "-C", self.path, "merge-base",
                 "--all", _name(first), _name(second)],
                capture_output=True, env=_clean_env(), timeout=BATCH_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as exc:
            raise AbRefused("git_failed",
                            "merge-base: %s" % type(exc).__name__) from None
        if run.returncode not in (0, 1):
            raise AbRefused("git_failed", "merge-base %s %s: %s"
                            % (first[:7], second[:7],
                               run.stderr[-200:].decode("utf-8", "replace")))
        return [line.split()[0].decode("ascii", "replace")
                for line in run.stdout.splitlines() if line.strip()]

    def flat(self, tree_sha: str) -> Dict[str, str]:
        """Every file under a tree, by path, as "mode id" — a chmod is a change too.

        One round of the pipe per depth: every directory of a level is read at
        once, and the whole listing is kept by (repository, tree id).
        """
        cached = _FLAT.get(self._key(tree_sha))
        if cached is not None:
            return cached
        if tree_sha in self._flat:
            return self._flat[tree_sha]
        out: Dict[str, str] = {}
        frontier = [("", tree_sha)]
        while frontier:
            answers = self.get_many([oid for _prefix, oid in frontier])
            below = []
            for prefix, oid in frontier:
                found = answers.get(oid)
                if found is None or found[1] != "tree":
                    raise AbRefused("git_failed", "%s is not a tree" % oid)
                for mode, name, child in self._entries(found[2]):
                    label = name.decode("utf-8", "surrogateescape")
                    if mode == TREE_MODE:
                        below.append((prefix + label + "/", child))
                    else:
                        out[prefix + label] = "%s %s" % (mode, child)
            frontier = below
        self._flat[tree_sha] = out
        _FLAT[self._key(tree_sha)] = out
        return out

    @staticmethod
    def _entries(data: bytes) -> List[Tuple[str, bytes, str]]:
        out, number = [], 0
        while number < len(data):
            space = data.index(b" ", number)
            zero = data.index(b"\0", space)
            mode = data[number:space].decode("ascii", "replace")
            name = data[space + 1:zero]
            oid = data[zero + 1:zero + 21].hex()
            number = zero + 21
            out.append((mode, name, oid))
        return out

    def content(self, path: str, blobs: Dict[str, str]) -> Optional[bytes]:
        entry = blobs.get(path)
        if entry is None:
            return None
        found = self.get(entry.split()[-1])
        return None if found is None else found[2]

    def oid(self, path: str, blobs: Dict[str, str]) -> Optional[str]:
        entry = blobs.get(path)
        return None if entry is None else entry.split()[-1]

    def tree_key(self, blobs: Dict[str, str]) -> str:
        """One tree's identity, for a caller that caches a parse of its files."""
        for tree, known in self._flat.items():
            if known is blobs:
                return tree
        return hashlib.sha256(repr(sorted(blobs.items())).encode()).hexdigest()


def change_map(left: Dict[str, str], right: Dict[str, str]) -> Dict[str, str]:
    """{path: "A" | "M" | "D"} between two tree listings."""
    out: Dict[str, str] = {}
    for path, oid in left.items():
        if path not in right:
            out[path] = "D"
        elif right[path] != oid:
            out[path] = "M"
    for path in right:
        if path not in left:
            out[path] = "A"
    return out


def is_test_py(path: str) -> bool:
    """A file unittest collects: under a tests folder, `test_*.py`."""
    return (in_test_scope(path) and path.endswith(".py")
            and path.rsplit("/", 1)[-1].startswith("test_"))


def _loader(objs: Objects, blobs: Dict[str, str]):
    """Read one tree's modules: a name is that tree's content, never the folder's."""

    def load(path: str):
        data = objs.content(path, blobs)
        return None if data is None else text_of(data)
    return load


def read_at(objs: Objects, blobs: Dict[str, str], path: str):
    """(ids, {class: modules it inherits from}) of one file at one tree.

    The modules come from the same tree, so a mixin of an older revision is that
    revision's mixin. `ab_ids` caches each parsed module by its own content, so a
    changed mixin is parsed afresh and nothing else is.
    """
    text = text_of(objs.content(path, blobs) or b"")
    return ab_ids.analyse(text, path, load=_loader(objs, blobs))


def ids_at(objs: Objects, blobs: Dict[str, str], path: str) -> List[str]:
    """The ids unittest would collect from one file at one tree."""
    return list(read_at(objs, blobs, path)[0])


def in_test_scope(path: str) -> bool:
    return path.startswith("tests/") or "/tests/" in path


def in_pinned_scope(path: str) -> bool:
    return in_test_scope(path) or path.startswith(BASELINE_GLOB)


# ---------------------------------------------------------------------------
# the facts: the one definition of what a repository says


def _walk(objs: Objects, start: str) -> Dict[str, Dict[str, Any]]:
    """Every commit reachable from `start`, in the order the walk met them."""
    return objs.walk(start)


def _reachable(sha: str, graph: Dict[str, Dict[str, Any]]) -> set:
    seen, stack = set(), [sha]
    while stack:
        one = stack.pop()
        if one in seen:
            continue
        seen.add(one)
        for parent in (graph.get(one) or {}).get("parents") or ():
            if parent not in seen:
                stack.append(parent)
    return seen


def _range(objs: Objects, base: str, head: str):
    graph = _walk(objs, head)
    contained = base in graph
    if not contained:
        graph.update({sha: info for sha, info in _walk(objs, base).items()
                      if sha not in graph})
    older = _reachable(base, graph)
    order = [sha for sha in graph if sha not in older]
    if not order:
        raise AbRefused("empty_range", "%s..%s holds no commit" % (base[:7], head[:7]))
    parents = {sha: list(graph[sha]["parents"]) for sha in order}
    return order, parents, graph, contained


def _merges(order: Sequence[str], graph: Dict[str, Dict[str, Any]],
            prs_by_merge: Dict[str, List[Any]]) -> List[Dict[str, Any]]:
    """Every commit with two parents, and the pull requests that name it."""
    merges = []
    for sha in order:
        heads = graph[sha]["parents"]
        if len(heads) < 2:
            continue
        numbers = list(prs_by_merge.get(sha) or [])
        merges.append({"merge_sha": sha, "first_parent": heads[0],
                       "head_sha": heads[1],
                       "pr": numbers[-1] if numbers else None, "prs": numbers})
    return merges


def _first_parent(sha: str, graph: Dict[str, Dict[str, Any]]) -> List[str]:
    return list((graph.get(sha) or {}).get("parents") or ())


def _intake(objs: Objects, graph: Dict[str, Dict[str, Any]], first: str,
            second: str, before: Dict[str, str], after: Dict[str, str]):
    """(is this merge main's own change taken over whole, why not, by path).

    Rule 5: M is the merge base of the two parents, and every path the merge
    differs on from its first parent must be one main changed between M and the
    second parent, one the sprint left as M had it, and carry the second parent's
    blob; every path that is main's change and the sprint's non-change must be
    taken over. A path both sides changed is no conflict only when both have the
    same blob. More than one merge base, or nothing to go on, is no intake. The
    answer names the wrong paths, the first of them first.
    """
    bases = objs.merge_bases(first, second)
    if len(bases) != 1:
        return False, ("%d merge bases" % len(bases)) if bases else "no merge base"
    middle = graph.get(bases[0]) or objs.commit(bases[0])
    theirs = graph.get(second) or objs.commit(second)
    at_base = objs.flat(middle["tree"])
    at_main = objs.flat(theirs["tree"])
    differences = change_map(before, after)
    if not differences:
        # git makes no empty merge of an ancestor; one is a commit by hand
        return False, "the merge takes nothing over: no intake"
    wrong: List[str] = []
    for path in sorted(set(before) | set(after) | set(at_base) | set(at_main)):
        main_moved = at_main.get(path) != at_base.get(path)
        sprint_moved = before.get(path) != at_base.get(path)
        reason = ""
        if main_moved and sprint_moved and before.get(path) != at_main.get(path):
            reason = "both sides changed it"
        elif path in differences and not main_moved:
            reason = "main did not change it"
        elif (path in differences or (main_moved and not sprint_moved)) \
                and after.get(path) != at_main.get(path):
            reason = "the intake does not carry main's blob"
        if reason:
            wrong.append("%s (%s)" % (path, reason))
            if len(wrong) >= 3:
                wrong.append("and more")
                break
    return (not wrong), "; ".join(wrong)


def facts(repo_path, base_ref, head_ref, prs: Sequence[Dict[str, Any]],
          main_ref=None, main_tree_sha=None) -> Dict[str, Any]:
    """The whole git half, rebuilt by `collect` on every compare."""
    objs = Objects(repo_path)
    try:
        base = objs.commit(base_ref)
        head = objs.commit(head_ref)
        if main_tree_sha and SHA40.match(str(main_tree_sha)):
            main_tree = str(main_tree_sha)
        elif main_ref:
            main_tree = objs.commit(main_ref)["tree"]
        else:
            raise AbRefused("spec_invalid", "admission.main_ref")
        base_files, head_files = objs.flat(base["tree"]), objs.flat(head["tree"])
        order, parents, graph, contained = _range(objs, base["sha"], head["sha"])
        in_range = set(order)

        by_merge: Dict[str, Any] = {}
        prs_by_merge: Dict[str, List[Any]] = {}
        branches: List[Tuple[Any, set]] = []
        for pr in prs or []:
            if not isinstance(pr, dict):
                continue
            merge = pr.get("merge_commit_sha") or pr.get("merge_sha")
            if not (isinstance(merge, str) and merge in in_range):
                continue                       # not merged inside the range
            number = pr.get("number")
            by_merge[merge] = number
            prs_by_merge.setdefault(merge, []).append(number)
            head_sha = (pr.get("head") or {}).get("sha") if isinstance(pr.get("head"), dict) \
                else pr.get("head_sha")
            if isinstance(head_sha, str) and SHA40.match(head_sha):
                reached = _reachable(head_sha, graph) & in_range
                if reached:
                    branches.append((pr.get("number"), reached))
        merges = _merges(order, graph, prs_by_merge)

        changed_of: Dict[str, Dict[str, str]] = {}
        for sha in order:
            heads = _first_parent(sha, graph)
            here = graph[sha]["tree"]
            if heads:
                changed_of[sha] = change_map(objs.flat(graph[heads[0]]["tree"]),
                                             objs.flat(here))
            else:
                changed_of[sha] = change_map({}, objs.flat(here))

        derived = _derived_paths(objs.content(DERIVED_PATH, base_files))
        def best_pr(sha: str):
            """The most specific pull request merged in the range that holds this commit."""
            found = [(len(reached), str(number), number)
                     for number, reached in branches if sha in reached]
            return min(found)[2] if found else None

        # B2: a merge owns the commits reachable from its second parent and not
        # from its first. Anything else on the first-parent line has no PR.
        attributed: Dict[str, Dict[str, Any]] = {}
        owned: Dict[str, str] = {}
        # B3: a merge on the first-parent line that no pull request names is
        # unattributed, also when a later PR was cut from it; off that line a
        # carried merge keeps the PR whose branch reaches it.
        line_order, current = [], head["sha"]
        while current in graph and current not in line_order:
            line_order.append(current)
            parents = graph[current]["parents"]
            if not parents:
                break
            current = parents[0]
        chain = set(line_order)
        main_commit = objs.commit(main_ref)["sha"] if main_ref else None
        main_reach = _reachable(main_commit, graph) if main_commit else set()
        for merge in merges:
            sha = merge["merge_sha"]
            kind = "merge" if merge["pr"] is not None else None
            why = ""
            if merge["pr"] is not None:
                pr = merge["pr"]
            elif sha in chain and main_commit:
                heads = graph[sha]["parents"]
                first, second = heads[0], heads[1]
                if len(heads) != 2:
                    why = "%d parents: an octopus is no intake" % len(heads)
                elif second == main_commit or second in main_reach:
                    good, why = _intake(
                        objs, graph, first, second,
                        objs.flat(graph[first]["tree"]), objs.flat(graph[sha]["tree"]))
                    if good:
                        kind, pr = "intake", None      # main's merge, no PR
                if kind is None:
                    pr = None
            elif sha in chain:
                pr = None
            else:
                pr = best_pr(sha)
            if kind is None:
                kind = "unattributed" if pr is None else "merge"
            row = {"kind": kind, "pr": pr, "files": []}
            if why:
                row["why"] = why
            attributed[sha] = row
            heads = graph[merge["merge_sha"]]["parents"]
            if len(heads) >= 2:
                for sha in _reachable(heads[1], graph) - _reachable(heads[0], graph):
                    if sha != merge["merge_sha"]:
                        owned[sha] = merge["merge_sha"]
        for sha in order:
            if sha in attributed:
                continue
            if sha in owned:
                other = attributed.get(owned[sha]) or {}
                attributed[sha] = {"kind": "pr", "pr": other.get("pr")}
                continue
            files = sorted(changed_of[sha])
            if files and set(files) <= set(derived):
                attributed[sha] = {"kind": "out_of_merge", "files": files}
            else:
                attributed[sha] = {"kind": "unattributed", "files": files}
        # a PR merged inside another PR's branch is carried by the outer merge too
        for merge in merges:
            heads = graph[merge["merge_sha"]]["parents"]
            if len(heads) >= 2:
                inside = _reachable(heads[1], graph) - _reachable(heads[0], graph)
                more = {number for other in merges
                        if other is not merge and other["merge_sha"] in inside
                        for number in (other.get("prs") or [])}
                if more:
                    merge["prs"] = sorted(set(merge.get("prs") or []) | more)
        steps = _steps(objs, order, graph, merges)

        pinned_diff = [[status, path]
                       for path, status in sorted(change_map(base_files, head_files).items())
                       if in_pinned_scope(path)]
        declaration_rows = _declarations(objs, base_files, head_files, prs, order,
                                         graph, changed_of)
        ids_base, _mods_base = _tree_ids(objs, base_files)
        ids_head, _mods_head = _tree_ids(objs, head_files)
        return {
            "base_sha": base["sha"], "base_tree_sha": base["tree"],
            "head_sha": head["sha"], "head_tree_sha": head["tree"],
            "base_contained": contained,
            "main_tree_sha": main_tree,
            "main_ref": main_commit,
            "commits": list(order),
            "merges": [{"merge_sha": one["merge_sha"],
                        "first_parent": one["first_parent"],
                        "head_sha": one["head_sha"], "pr": one["pr"],
                        "prs": one["prs"]}
                       for one in merges],
            "attribution": attributed,
            "line": line_order,
            "derived": {"paths": derived},
            "pinned_diff": pinned_diff,
            "ids": {"base": {path: list(rows) for path, rows in sorted(ids_base.items())},
                    "head": {path: list(rows) for path, rows in sorted(ids_head.items())}},
            "baseline": {"base": _baseline(objs, base_files, base["sha"]),
                         "head": _baseline(objs, head_files, head["sha"])},
            "manifest": _manifest(objs, base_files, head_files),
            "tests_files": {
                "base": {path: oid for path, oid in base_files.items()
                         if in_test_scope(path)},
                "head": {path: oid for path, oid in head_files.items()
                         if in_test_scope(path)},
            },
            "test_files": {
                "base": _with_tests(objs, base_files),
                "head": _with_tests(objs, head_files),
            },
            "declarations": declaration_rows,
            "steps": steps,
        }
    finally:
        objs.close()


def _tree_ids(objs: Objects, blobs: Dict[str, str]):
    """({file: [ids]}, {file: {class: modules}}) for every test file of one tree."""
    ids: Dict[str, List[str]] = {}
    modules: Dict[str, Dict[str, List[str]]] = {}
    paths = [path for path in sorted(blobs) if is_test_py(path)]
    objs.get_many([blobs[path].split()[-1] for path in paths])
    for path in paths:
        ids[path], modules[path] = read_at(objs, blobs, path)
    return ids, modules


def step_facts(before: Dict[str, str], after: Dict[str, str], read,
               merge: str = "", first_parent: str = "",
               numbers: Sequence[Any] = ()) -> Dict[str, Any]:
    """One step's own change set, from its two trees (ruling 1, G3).

    Pure but for `read(path, blobs) -> (ids, {class: modules})`: the test files
    with A, D or M against the first parent; the ids that went (with their file)
    or came (with their file) over *all* test files of the two trees, so a
    changed mixin module counts; the identical file moves; and, for the ids a
    `changed` row may name, the modules each test file's classes inherit from.
    """
    changed = {path: status for path, status in change_map(before, after).items()
               if in_test_scope(path)}
    renamed, gone, came = [], {}, {}
    ids_before, mods_before, ids_after, mods_after = {}, {}, {}, {}
    for path in sorted(before):
        if is_test_py(path):
            ids_before[path], mods_before[path] = read(path, before)
    for path in sorted(after):
        if is_test_py(path):
            ids_after[path], mods_after[path] = read(path, after)
    all_before = {one for rows in ids_before.values() for one in rows}
    all_after = {one for rows in ids_after.values() for one in rows}
    for one in all_before - all_after:
        gone[one] = one.split("::", 1)[0]
    for one in all_after - all_before:
        came[one] = one.split("::", 1)[0]
    by_entry: Dict[str, List[str]] = {}
    for path, status in sorted(changed.items()):
        if status == "D":
            by_entry.setdefault(before[path], []).append(path)
    for path, status in sorted(changed.items()):
        if status != "A":
            continue
        partners = by_entry.get(after[path]) or []
        if partners:
            renamed.append([partners.pop(0), path])
    sides = {one for pair in renamed for one in pair}
    files_info: Dict[str, Dict[str, Any]] = {}
    modules: Dict[str, List[str]] = {}
    for path in sorted(set(ids_before) | set(ids_after)):
        here = []
        for table in (mods_before.get(path) or {}, mods_after.get(path) or {}):
            for rows in table.values():
                for one in rows:
                    if one not in here:
                        here.append(one)
        if path in changed or any(one in changed or one in sides for one in here):
            modules[path] = here
    for path in sorted(changed):
        files_info[path] = {"before": ids_before.get(path) or [],
                            "after": ids_after.get(path) or []}
    return {"pr": numbers[-1] if numbers else None, "prs": list(numbers),
            "merge": merge, "first_parent": first_parent,
            "renamed": renamed,
            "files": {path: status for path, status in sorted(changed.items())},
            "gone": {one: gone[one] for one in sorted(gone)},
            "new": {one: came[one] for one in sorted(came)},
            "changed_ids": files_info,
            "modules": modules}


def _steps(objs: Objects, order: Sequence[str],
           graph: Dict[str, Dict[str, Any]],
           merges: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each pull request's merge, checked against its first parent (see step_facts)."""
    out: List[Dict[str, Any]] = []
    for merge in merges:
        numbers = merge.get("prs") or []
        heads = graph[merge["merge_sha"]]["parents"]
        if not numbers or len(heads) < 2:
            continue
        before = objs.flat(graph[heads[0]]["tree"])
        after = objs.flat(graph[merge["merge_sha"]]["tree"])
        out.append(step_facts(before, after,
                              lambda path, blobs: read_at(objs, blobs, path),
                              merge["merge_sha"], heads[0], numbers))
    return out


def _derived_paths(blob: Optional[bytes]) -> List[str]:
    if blob is None:
        return []
    try:
        data = json.loads(text_of(blob))
    except ValueError:
        raise AbRefused("derived_invalid", "%s is not JSON" % DERIVED_PATH) from None
    if not isinstance(data, dict):
        raise AbRefused("derived_invalid", "%s is not an object" % DERIVED_PATH)
    paths = data.get("paths")
    if paths is None:
        return []
    if not isinstance(paths, list) or not all(isinstance(one, str) and one
                                              for one in paths):
        raise AbRefused("derived_invalid", "paths is not a list of paths")
    return list(paths)


def _json(objs: Objects, blobs: Dict[str, str], path: str, what: str):
    data = objs.content(path, blobs)
    if data is None:
        return None
    try:
        return json.loads(text_of(data))
    except ValueError:
        raise AbRefused("%s_invalid" % what, "%s is not JSON" % path) from None


def _baseline(objs: Objects, blobs: Dict[str, str], commit: str) -> Dict[str, int]:
    data = _json(objs, blobs, BASELINE_PATH, "baseline")
    if data is None:
        raise AbRefused("baseline_missing", "%s at %s" % (BASELINE_PATH, commit[:7]))
    if not isinstance(data, dict):
        raise AbRefused("baseline_invalid", "%s is not an object" % BASELINE_PATH)
    counts: Dict[str, int] = {}
    for suite, value in data.items():
        if isinstance(value, dict) and isinstance(value.get("ran"), int):
            counts[suite] = value["ran"]
    return counts


def _manifest(objs: Objects, base_blobs: Dict[str, str],
              head_blobs: Dict[str, str]) -> Dict[str, Any]:
    """The manifest read at the base; one the sprint brings is read at the head."""
    found = base_blobs.get(MANIFEST_PATH)
    source = "base"
    if found is None:
        found = head_blobs.get(MANIFEST_PATH)
        source = "head"
    if found is None:
        raise AbRefused("manifest_missing", MANIFEST_PATH)
    given = objs.get(str(found).split()[-1])
    if given is None:
        raise AbRefused("manifest_missing", MANIFEST_PATH)
    try:
        data = json.loads(text_of(given[2]))
    except ValueError:
        raise AbRefused("manifest_invalid", "%s is not JSON" % MANIFEST_PATH) from None
    if not isinstance(data, dict):
        raise AbRefused("manifest_invalid", "%s is not an object" % MANIFEST_PATH)
    suites = data.get("suites")
    if not isinstance(suites, list) or not suites or not all(
            isinstance(one, str) and one for one in suites):
        raise AbRefused("manifest_invalid", "suites is not a list of names")
    outputs = data.get("outputs") or []
    if not isinstance(outputs, list) or not all(
            isinstance(one, str) and one for one in outputs):
        raise AbRefused("manifest_invalid", "outputs is not a list of paths")
    workflows = data.get("workflows") or []
    if not isinstance(workflows, list) or not all(
            isinstance(one, str) and one for one in workflows):
        raise AbRefused("manifest_invalid", "workflows is not a list of names")
    steps = data.get("test_steps") or {}
    if not isinstance(steps, dict) or not all(
            isinstance(key, str) and isinstance(value, str) and value
            for key, value in steps.items()):
        raise AbRefused("manifest_invalid", "test_steps is not a name per workflow")
    steps = dict(steps)
    head_suites = list(suites)
    head_entry = head_blobs.get(MANIFEST_PATH)
    if head_entry is not None:
        other = objs.get(str(head_entry).split()[-1])
        if other is not None:
            try:
                more = json.loads(text_of(other[2]))
            except ValueError:
                more = None
            if isinstance(more, dict) and isinstance(more.get("suites"), list) \
                    and all(isinstance(one, str) and one for one in more["suites"]):
                head_suites = list(more["suites"])
    if source == "base":
        # A base manifest written before this field existed is completed by the
        # head's names, never by a guess: a wrong step name only turns every
        # attempt into a lost one, so the sprint cannot gain by it.
        short = [one for one in workflows if not steps.get(one)]
        if short:
            head_entry = head_blobs.get(MANIFEST_PATH)
            other = objs.get(str(head_entry).split()[-1]) if head_entry else None
            if other is not None:
                try:
                    more = (json.loads(text_of(other[2])) or {}).get("test_steps") or {}
                except (ValueError, AttributeError):
                    more = {}
                for workflow in short:
                    if isinstance(more.get(workflow), str) and more[workflow]:
                        steps[workflow] = more[workflow]
    return {"path": MANIFEST_PATH, "source": source,
            "sha256": hashlib.sha256(given[2]).hexdigest(),
            "suites": list(suites), "head_suites": head_suites,
            "workflows": list(workflows),
            "test_steps": dict(steps), "outputs": list(outputs),
            "commands": data.get("commands") or []}


def _declarations(objs: Objects, base_blobs: Dict[str, str], head_blobs: Dict[str, str],
                  prs: Sequence[Dict[str, Any]], order: Sequence[str],
                  graph: Dict[str, Dict[str, Any]],
                  changed_of: Dict[str, Dict[str, str]]) -> List[Dict[str, Any]]:
    """The declaration file of every step PR whose merge lies in base..head.

    A file is *preregistered* when the commit that added it lies on the PR's own
    branch and no commit after the PR's merge touched it. Anything else came
    later and is late. A PR whose merge is outside the range is older: ignored.
    """
    in_range = set(order)
    touched: Dict[str, List[Tuple[str, str]]] = {}
    for sha in order:
        parents = (graph.get(sha) or {}).get("parents") or ()
        if len(parents) >= 2:
            # a merge touched a file only when its blob differs from every parent's
            here = objs.flat(graph[sha]["tree"])
            others = [objs.flat(graph[one]["tree"]) for one in parents]
            changed = {path: "M" for path in here
                       if path.startswith(DECL_ROOT + "/")
                       and all(here.get(path) != other.get(path) for other in others)}
        else:
            changed = changed_of.get(sha) or {}
        for path, status in changed.items():
            if path.startswith(DECL_ROOT + "/"):
                touched.setdefault(path, []).append((sha, status))
    out: List[Dict[str, Any]] = []
    for pr in prs or []:
        if not isinstance(pr, dict):
            continue
        number = pr.get("number")
        merge = pr.get("merge_commit_sha") or pr.get("merge_sha")
        head_sha = (pr.get("head") or {}).get("sha") if isinstance(pr.get("head"), dict) \
            else (pr.get("head_sha") or (pr.get("head") if isinstance(pr.get("head"), str) else None))
        if not isinstance(number, (int, str)) or not SHA40.match(str(merge or "")):
            continue
        path = "%s/%s.json" % (DECL_ROOT, number)
        if str(merge) not in in_range:
            out.append({"pr": number, "path": path, "registered": "older",
                        "entries": []})
            continue
        if path not in head_blobs:
            out.append({"pr": number, "path": path, "registered": "absent",
                        "entries": []})
            continue
        rows = _json(objs, {path: head_blobs[path]}, path, "declaration")
        entries = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                raise AbRefused("declaration_invalid", "%s: a row is not an object"
                                % path)
            kind = row.get("kind")
            if kind == "renamed":
                if not (isinstance(row.get("from"), str) and isinstance(row.get("to"), str)
                        and row["from"] and row["to"]):
                    raise AbRefused("declaration_invalid",
                                    "%s: a rename needs from and to" % path)
                entries.append({"from": row["from"], "to": row["to"], "kind": "renamed"})
                continue
            if not isinstance(row.get("test"), str) or not row["test"]:
                raise AbRefused("declaration_invalid", "%s: a row has no test" % path)
            if kind not in ("added", "changed", "dropped", "newly_skipped"):
                raise AbRefused("declaration_invalid", "%s: kind %r" % (path, kind))
            entries.append({"test": row["test"], "kind": kind})
        touches = touched.get(path) or []
        after = _reachable(str(merge), graph)
        later = [sha for sha, status in touches if sha not in after]
        own = _reachable(str(head_sha), graph) if head_sha and SHA40.match(str(head_sha)) \
            else set()
        # positive evidence, never the absence of a touch: the commit that left the
        # file as it stands (head's blob) is on the PR's own branch or is its own
        # merge. A file only main brought (an intake), or one the branch wrote and
        # then removed, has no such commit and is late.
        wanted = head_blobs[path]
        brought = [sha for sha, status in touches
                   if (sha == str(merge) or sha in own)
                   and objs.flat(graph[sha]["tree"]).get(path) == wanted]
        if later or not brought:
            registered = "late"
        else:
            registered = "preregistered"
        out.append({"pr": number, "path": path, "registered": registered,
                    "entries": entries})
    return out


# ---------------------------------------------------------------------------
# the pinned check's step summary


_OCTAL = re.compile(rb"\\([0-7]{3})")


def _unquote(value: str) -> str:
    """git's own quoting of a name that is not ASCII, undone."""
    if not (len(value) >= 2 and value.startswith('"') and value.endswith('"')):
        return value
    body = value[1:-1].encode("utf-8", "surrogateescape")
    body = _OCTAL.sub(lambda found: bytes([int(found.group(1), 8)]), body)
    body = body.replace(b"\\\\", b"\\").replace(b'\\"', b'"') \
        .replace(b"\\t", b"\t").replace(b"\\n", b"\n")
    return body.decode("utf-8", "surrogateescape")


def parse_summary(text: str) -> Dict[str, Any]:
    """The two lists `pinned-check.yml` appends: changed-or-deleted, own files."""
    lines = (text or "").splitlines()
    blocks: List[List[str]] = []
    number = 0
    while number < len(lines):
        if lines[number].strip().startswith("#"):
            block: List[str] = []
            fence = False
            number += 1
            while number < len(lines):
                probe = lines[number].strip()
                if probe.startswith("```"):
                    fence = not fence
                    number += 1
                    if not fence:
                        break
                    continue
                if fence:
                    block.append(lines[number])
                number += 1
            blocks.append(block)
            continue
        number += 1
    if len(blocks) < 2:
        raise AbRefused("pinned_summary_invalid",
                        "the summary holds %d fenced lists, the check prints two"
                        % len(blocks))
    entries: List[List[str]] = []
    for line in blocks[0]:
        line = line.strip()
        if not line or line == "none":
            continue
        status, sep, path = line.partition("\t")
        if not sep:
            raise AbRefused("pinned_summary_invalid",
                            "a line of the first list is not status<TAB>path")
        entries.append([status.strip()[:1], _unquote(path.strip())])
    own = [_unquote(line.strip()) for line in blocks[1]
           if line.strip() and line.strip() != "none"]
    return {"changed": sorted(entries, key=lambda one: (one[1], one[0])),
            "own": sorted(own)}


# ---------------------------------------------------------------------------
# test ids, read from a test file's source


_WITH_TESTS: Dict[str, List[str]] = {}


def _with_tests(objs: Objects, blobs: Dict[str, str]) -> List[str]:
    """The test files of one tree that hold at least one test."""
    tree = objs.tree_key(blobs)
    if tree in _WITH_TESTS:
        return list(_WITH_TESTS[tree])
    out: List[str] = []
    for path in sorted(blobs):
        if not in_test_scope(path) or not path.endswith(".py"):
            continue
        if not path.rsplit("/", 1)[-1].startswith("test_"):
            continue
        if ids_at(objs, blobs, path):
            out.append(path)
    _WITH_TESTS[tree] = list(out)
    return out


# ---------------------------------------------------------------------------
# declare


def declaration_rows(objs: Objects, base: str, head: str) -> List[Dict[str, str]]:
    """What one branch changed among the tests: a row per file and per moved id.

    Built from `step_facts`, so the ids a changed mixin module brings or takes are
    named too: every id the branch lost or gained has its own row, whatever file
    it is written in.
    """
    base_files, head_files = objs.flat(base), objs.flat(head)
    step = step_facts(base_files, head_files,
                      lambda path, blobs: read_at(objs, blobs, path))
    changed = step["files"]
    moved_from = {pair[0] for pair in step["renamed"]}
    moved_to = {pair[1] for pair in step["renamed"]}
    rows: List[Dict[str, str]] = []
    for old, new in step["renamed"]:
        rows.append({"from": old, "to": new, "kind": "renamed"})
        gone = {one for one, home in step["gone"].items() if home == old}
        came = {one for one, home in step["new"].items() if home == new}
        paired = {(one.split("::", 1)[1]) for one in gone
                  if "%s::%s" % (new, one.split("::", 1)[1]) in came}
        for one in sorted(gone):
            if one.split("::", 1)[1] not in paired:
                rows.append({"test": one, "kind": "dropped"})
        for one in sorted(came):
            if one.split("::", 1)[1] not in paired:
                rows.append({"test": one, "kind": "added"})
    for path in sorted(changed):
        status = changed[path]
        if path in moved_from or path in moved_to:
            continue
        rows.append({"test": path, "kind": {"D": "dropped", "A": "added",
                                            "M": "changed"}[status]})
    for one in sorted(step["gone"]):
        if one.split("::", 1)[0] not in moved_from:
            rows.append({"test": one, "kind": "dropped"})
    for one in sorted(step["new"]):
        if one.split("::", 1)[0] not in moved_to:
            rows.append({"test": one, "kind": "added"})
    return rows


def _moved_ids(objs: Objects, base_files: Dict[str, str], head_files: Dict[str, str],
               old: str, new: str) -> List[Dict[str, str]]:
    """The ids that went away or appeared inside a changed (or moved) test file."""
    before = ids_at(objs, base_files, old) if old in base_files else []
    after = ids_at(objs, head_files, new) if new in head_files else []
    gone = {one.split("::", 1)[1] for one in before} - \
        {one.split("::", 1)[1] for one in after}
    came = {one.split("::", 1)[1] for one in after} - \
        {one.split("::", 1)[1] for one in before}
    rows = [{"test": "%s::%s" % (old, name), "kind": "dropped"} for name in sorted(gone)]
    rows += [{"test": "%s::%s" % (new, name), "kind": "added"} for name in sorted(came)]
    return rows


def declare(repo_path, base_ref, head_ref, pr) -> Dict[str, Any]:
    """The declaration file of one step PR, from its diff against the base."""
    objs = Objects(repo_path)
    try:
        base, head = objs.commit(base_ref), objs.commit(head_ref)
        rows = declaration_rows(objs, base["tree"], head["tree"])
    finally:
        objs.close()
    return {"pr": pr, "path": "%s/%s.json" % (DECL_ROOT, pr), "rows": rows}
