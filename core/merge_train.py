#!/usr/bin/env python3
"""merge_train — the MRG-3 merge train: compose, test once, land nothing else.

Plan 2 row MRG-3 / R15 fixes seven rules; this module is that mechanism and
nothing more:

  1. Entry — a step PR enters when the host's run for its own head is
     `success` for that exact head. That run is the entry ticket and is read,
     never repeated because another PR merged.
  2. Order — declared dependency order, then ready time; a PR whose
     dependency is neither merged nor earlier in the same batch is not
     composed.
  3. Compose — the train merges the queued heads onto the current integration
     head in its own scratch clone, one merge commit per PR. A PR that
     conflicts is left out at once and spends no run; its dependents go with
     it. The lanes compose nothing.
  4. Derived files — the declaration `derived.json` is read from the *base*
     commit, never from a PR; a PR whose diff touches it or a declared file is
     left out. On the composed tree each declared command runs, its result is
     committed as the batch's one regeneration commit, and the command runs
     again: the tree must stay clean, or the composition is red.
  5. Test — the composed head is pushed to one batch branch and one run is
     started for exactly that SHA, with the base ref pointing at that SHA (the
     state the base ref will be in after the merge). Only `success` for that
     SHA lands.
  6. Red — nothing merges as composed. The train bisects over the order by
     prefix composition (at most ceil(log2 n) probes), ejects the first PR at
     which the composition turns red together with its log, ejects every PR
     that declared a dependency on it, and re-composes and re-tests the rest.
  7. No stale head — the merge call carries the composed head and the base
     head the batch was composed on; a host that refuses the moved base voids
     the batch and the train composes again. After the merge the integration
     head's tree must equal the tested tree, or the train pages.

Never green: `pending`, `cancelled`, `unknown`, `error`, a missing run, and a
run for another SHA. An unreadable head, an unreadable run and an unreadable
derived rule make the train refuse to land; none of them is read as empty.

Injected interfaces (to be reconciled with S2-IF's CodeHost):

    host.read_head(ref) -> sha                     or HostUnreadable
    host.tree_of(rev) -> tree sha
    host.read_run(run_id) -> RunState              or HostUnreadable
    host.open_pr(head_ref, base_ref, title, body) -> number
    host.open_pr_state(number) -> PrState
    host.merge(number, expected_head=..., expected_base=..., message=...) -> sha
                                                   or BaseMoved
    runner.run(sha, base_ref=..., base_sha=..., label=...) -> RunState

The push is the transport's (`ScratchRepo.push`), because a push needs git
objects and a credential; S5 gives the governor its own transport. What the
train does not decide: which of two interacting PRs is wrong, whether an
ejected PR's step is still wanted, and where a page goes.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

DERIVED_RULE_PATH = "derived.json"

# The only value that counts as green. Every other value a host reports is not
# success (rule 5); a missing or unreadable run refuses to land.
GREEN = "success"
RED = "failure"


class TrainRefused(RuntimeError):
    """The train refuses to land. Never read as an empty batch or a green one."""


class HostUnreadable(RuntimeError):
    """A head, a run or a PR the host could not read (raised by an adapter)."""


class BaseMoved(RuntimeError):
    """The host refused the merge: the integration head is not the composed base."""

    def __init__(self, expected, found):
        self.expected = expected
        self.found = found
        super().__init__(f"base moved: composed on {expected}, found {found}")


@dataclass(frozen=True)
class RunState:
    run_id: str
    sha: str
    status: str
    log: str = ""

    @property
    def green(self):
        return self.status == GREEN


@dataclass(frozen=True)
class PrState:
    number: int
    ref: str
    head_sha: str
    base_ref: str
    state: str = "open"


@dataclass(frozen=True)
class Resolution:
    """A hand resolution of a composition conflict.

    `take` keeps one side of a conflicted path wholesale (`"batch"` or `"pr"`),
    `patch` applies a unified diff after the conflicted merge, and `dropped`
    declares, per path, the reason a change from one of the two parents is
    dropped; every dropped change must be declared or the batch stops (R23,
    5.1: a lost change is named, never lost silently).
    """

    patch: Optional[str] = None
    take: Mapping[str, str] = field(default_factory=dict)
    dropped: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class QueueEntry:
    number: int
    ref: str
    depends_on: Tuple[int, ...] = ()
    ready_at: float = 0.0
    entry_run: Optional[str] = None
    head_sha: Optional[str] = None
    resolution: Optional[Resolution] = None


@dataclass(frozen=True)
class DerivedRule:
    path: str
    command: Tuple[str, ...]
    regenerate: bool = True
    outputs: Tuple[str, ...] = ()


def _safe_repo_path(path):
    """A declared path must be repo-relative and inside the repo."""
    text = str(path)
    if not text:
        raise TrainRefused("derived rule: empty path")
    if os.path.isabs(text) or os.path.splitdrive(text)[0]:
        raise TrainRefused(f"derived rule: absolute path {text!r}")
    parts = text.replace("\\", "/").split("/")
    if ".." in parts or "" in parts:
        raise TrainRefused(f"derived rule: a path outside the repo: {text!r}")
    return "/".join(parts)


def read_derived(repo, base_sha, path=DERIVED_RULE_PATH):
    """The derived rules at `base_sha`; () only when the file is absent.

    A present declaration that cannot be read, parsed or understood refuses: a
    rule read as "none" would land a stale generated file.
    """
    raw = repo.read(base_sha, path)
    if raw is None:
        return ()
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise TrainRefused(f"{path} at {base_sha[:12]} is not readable JSON: {exc}")
    if not isinstance(doc, dict) or set(doc) != {"derived"}:
        raise TrainRefused(f"{path} at {base_sha[:12]} is not an object with one "
                           f"'derived' key")
    entries = doc["derived"]
    if not isinstance(entries, list):
        raise TrainRefused(f"{path}: 'derived' is not a list")
    rules, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise TrainRefused(f"{path}: a derived entry is not an object")
        unknown = set(entry) - {"path", "command", "regenerate", "outputs"}
        if unknown:
            raise TrainRefused(f"{path}: unknown derived keys {sorted(unknown)}")
        for key in ("path", "command"):
            if key not in entry:
                raise TrainRefused(f"{path}: a derived entry has no {key!r}")
        rule_path = _safe_repo_path(entry["path"])
        command = entry["command"]
        if (not isinstance(command, list) or not command
                or not all(isinstance(part, str) and part for part in command)):
            raise TrainRefused(f"{path}: {rule_path} has no non-empty command list")
        regenerate = entry.get("regenerate", True)
        if not isinstance(regenerate, bool):
            raise TrainRefused(f"{path}: {rule_path} 'regenerate' is not a boolean")
        outputs = entry.get("outputs") or [rule_path]
        if not isinstance(outputs, list) or not outputs:
            raise TrainRefused(f"{path}: {rule_path} 'outputs' is not a non-empty list")
        outputs = tuple(_safe_repo_path(item) for item in outputs)
        if rule_path not in outputs:
            raise TrainRefused(f"{path}: {rule_path} is not among its own outputs")
        if rule_path in seen:
            raise TrainRefused(f"{path}: {rule_path} is declared twice")
        seen.add(rule_path)
        rules.append(DerivedRule(rule_path, tuple(command), regenerate, outputs))
    return tuple(rules)


def _git(args, cwd=None, git_dir=None):
    command = ["git"]
    if git_dir:
        command += ["--git-dir", str(git_dir)]
    command += ["-c", "core.autocrlf=false", "-c", "commit.gpgsign=false",
                "-c", "advice.detachedHead=false",
                "-c", "user.name=bvh-train", "-c", "user.email=train@example.invalid"]
    command += list(args)
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(command, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", env=env)


@dataclass(frozen=True)
class MergeOutcome:
    ok: bool
    conflict: bool
    paths: Tuple[str, ...] = ()
    note: str = ""


class ScratchRepo:
    """The train's own clone: composition, the derived commands and the push."""

    def __init__(self, remote, path):
        self.remote = str(remote)
        self.path = Path(path)
        if not (self.path / ".git").exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            out = _git(["clone", "--quiet", self.remote, str(self.path)])
            if out.returncode != 0:
                raise TrainRefused(f"scratch clone of {self.remote} failed: "
                                   f"{out.stderr.strip()[:400]}")

    def fetch(self):
        out = _git(["fetch", "--quiet", "--prune", "origin"], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"fetch failed: {out.stderr.strip()[:400]}")

    def has_object(self, sha):
        return _git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=self.path).returncode == 0

    def ensure(self, sha):
        if not self.has_object(sha):
            self.fetch()
        if not self.has_object(sha):
            raise TrainRefused(f"head {sha[:12]} is not on the host")

    def reset(self, sha):
        self.ensure(sha)
        for args in (["checkout", "--quiet", "--force", "--detach", sha],
                     ["reset", "--quiet", "--hard", sha],
                     ["clean", "--quiet", "-ffdx"]):
            out = _git(args, cwd=self.path)
            if out.returncode != 0:
                raise TrainRefused(f"scratch reset to {sha[:12]} failed: "
                                   f"{out.stderr.strip()[:400]}")

    def head(self):
        return _git(["rev-parse", "HEAD"], cwd=self.path).stdout.strip()

    def tree(self, rev="HEAD"):
        out = _git(["rev-parse", f"{rev}^{{tree}}"], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"tree of {str(rev)[:12]} cannot be read")
        return out.stdout.strip()

    def merge_base(self, left, right):
        out = _git(["merge-base", left, right], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"no merge base for {left[:12]} and {right[:12]}")
        return out.stdout.strip()

    def is_ancestor(self, maybe_ancestor, rev):
        return _git(["merge-base", "--is-ancestor", maybe_ancestor, rev],
                    cwd=self.path).returncode == 0

    def merge(self, sha, message):
        self.ensure(sha)
        out = _git(["merge", "--no-ff", "--no-edit", "-m", message, sha], cwd=self.path)
        if out.returncode == 0:
            return MergeOutcome(True, False)
        return MergeOutcome(False, bool(self.conflict_paths()), self.conflict_paths(),
                            (out.stdout + out.stderr).strip()[-400:])

    def conflict_paths(self):
        out = _git(["diff", "--name-only", "--diff-filter=U"], cwd=self.path)
        return tuple(sorted(line.strip() for line in out.stdout.splitlines() if line.strip()))

    def take_side(self, path, side):
        """Keep one side of a conflicted path: `batch` (ours) or `pr` (theirs)."""
        if side not in ("batch", "pr"):
            raise TrainRefused(f"resolution: take {side!r} is not batch or pr")
        flag = "--ours" if side == "batch" else "--theirs"
        out = _git(["checkout", flag, "--", path], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"resolution: cannot take {side} of {path}: "
                               f"{out.stderr.strip()[:300]}")
        add = _git(["add", "--", path], cwd=self.path)
        if add.returncode != 0:
            raise TrainRefused(f"resolution: cannot stage {path}")

    def apply_patch(self, patch_path):
        check = _git(["apply", "--check", str(patch_path)], cwd=self.path)
        if check.returncode != 0:
            return False, check.stderr.strip()[:400]
        out = _git(["apply", "--index", str(patch_path)], cwd=self.path)
        return out.returncode == 0, out.stderr.strip()[:400]

    def commit_all(self, message):
        out = _git(["add", "-A", "."], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"git add failed: {out.stderr.strip()[:400]}")
        out = _git(["commit", "--quiet", "--no-verify", "-m", message], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"commit failed: {out.stderr.strip()[:400]}")
        return self.head()

    def commit_resolution(self, message):
        conflicts = self.conflict_paths()
        if conflicts:
            return False, list(conflicts)
        return True, self.commit_all(message)

    def status_paths(self):
        out = _git(["status", "--porcelain", "-uall"], cwd=self.path)
        paths = []
        for line in out.stdout.splitlines():
            if len(line) < 4:
                continue
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            paths.append(path.strip('"'))
        return sorted(set(paths))

    def changed_paths(self, left, right):
        out = _git(["diff", "--no-renames", "--name-status", left, right], cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"diff {left[:12]}..{right[:12]} cannot be read")
        pairs = []
        for line in out.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                pairs.append((parts[0].strip(), parts[-1].strip()))
        return pairs

    def read(self, rev, path):
        """The bytes of `path` at `rev`, or None only when the path is absent.

        An unreadable commit or tree refuses: a file read as absent is how a
        derived rule or a change comparison turns into "nothing to check".
        """
        if not self.has_object(rev):
            self.fetch()
            if not self.has_object(rev):
                raise TrainRefused(f"commit {rev[:12]} cannot be read")
        tree = _git(["ls-tree", "--name-only", rev, "--", path], cwd=self.path)
        if tree.returncode != 0:
            raise TrainRefused(f"the tree at {rev[:12]} cannot be read")
        if not tree.stdout.strip():
            return None
        out = subprocess.run(
            ["git", "-c", "core.autocrlf=false", "show", f"{rev}:{path}"],
            cwd=str(self.path), capture_output=True,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        if out.returncode != 0:
            raise TrainRefused(f"{path} at {rev[:12]} cannot be read")
        return out.stdout

    def run_command(self, command):
        out = subprocess.run(list(command), cwd=str(self.path), capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             env=dict(os.environ))
        return out.returncode, (out.stdout or "") + (out.stderr or "")

    def push(self, ref, sha, message):
        self.ensure(sha)
        out = _git(["push", "--quiet", "--force", "origin", f"{sha}:refs/heads/{ref}"],
                   cwd=self.path)
        if out.returncode != 0:
            raise TrainRefused(f"push of {sha[:12]} to {ref} failed: "
                               f"{out.stderr.strip()[:400]}")

    def dropped_changes(self, base_sha, left, right, result):
        """Changes one parent made that the resolved result does not carry.

        For every path a parent changed relative to the merge base, the parent's
        version either survived the resolution verbatim or it did not; a version
        that did not survive is a dropped change and is named with its side. A
        three-way merge that keeps both sides verbatim names nothing.
        """
        dropped = []
        for side_name, side in (("batch", left), ("pr", right)):
            for status, path in self.changed_paths(base_sha, side):
                if self.read(result, path) == self.read(side, path):
                    continue
                dropped.append({"path": path, "side": side_name, "status": status})
        return dropped


class LocalGitHost:
    """A bare repository on this machine, standing in for the code host.

    The adapter the tests and the CLI use. Not the GitHub host: that one is
    S5's, behind the same reads and the same three writes.
    """

    def __init__(self, remote, refs=None, runs_dir=None, base_ref=None):
        self.remote = str(remote)
        self.refs = dict(refs or {})
        self.runs_dir = Path(runs_dir) if runs_dir else None
        self.base_ref = base_ref
        self.prs = {}
        self.opens = []
        self.merges = []

    def read_head(self, ref):
        out = _git(["rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}"],
                   git_dir=self.remote)
        sha = out.stdout.strip()
        if out.returncode != 0 or not sha:
            raise HostUnreadable(f"no head for {ref!r} on the host")
        return sha

    def tree_of(self, rev):
        out = _git(["rev-parse", "--verify", f"{rev}^{{tree}}"], git_dir=self.remote)
        sha = out.stdout.strip()
        if out.returncode != 0 or not sha:
            raise HostUnreadable(f"no tree for {rev[:12]}")
        return sha

    def read_run(self, run_id):
        if not run_id or self.runs_dir is None:
            raise HostUnreadable(f"no run {run_id!r}")
        path = self.runs_dir / f"{run_id}.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HostUnreadable(f"run {run_id!r} cannot be read: {exc}")
        try:
            return RunState(doc["run_id"], doc["sha"], doc["status"], doc.get("log", ""))
        except (KeyError, TypeError) as exc:
            raise HostUnreadable(f"run {run_id!r} has the wrong shape: {exc}")

    def open_pr(self, head_ref, base_ref, title, body):
        number = len(self.opens) + 1
        self.base_ref = base_ref
        state = PrState(number, head_ref, self.read_head(head_ref), base_ref)
        self.prs[number] = state
        self.opens.append({"number": number, "head_ref": head_ref, "base_ref": base_ref,
                           "title": title, "body": body})
        return number

    def open_pr_state(self, number):
        if number not in self.prs:
            raise HostUnreadable(f"no PR {number}")
        return self.prs[number]

    def merge(self, number, *, expected_head, expected_base, message):
        state = self.open_pr_state(number)
        current = self.read_head(state.base_ref)
        if current != expected_base:
            raise BaseMoved(expected_base, current)
        if state.head_sha != expected_head:
            raise BaseMoved(expected_head, state.head_sha)
        if _git(["merge-base", "--is-ancestor", expected_base, expected_head],
                git_dir=self.remote).returncode != 0:
            raise BaseMoved(expected_base, expected_head)
        out = _git(["update-ref", f"refs/heads/{state.base_ref}", expected_head],
                   git_dir=self.remote)
        if out.returncode != 0:
            raise TrainRefused(f"the host could not move {state.base_ref}: "
                               f"{out.stderr.strip()[:400]}")
        self.merges.append({"pr": number, "head": expected_head, "base": expected_base,
                            "message": message})
        return expected_head


class LocalRunHost:
    """A stub CI: clone the composed head, point the base ref at it, run a command."""

    def __init__(self, remote, runs_dir, command, base_ref="integration/s1"):
        self.remote = str(remote)
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.command = list(command)
        self.base_ref = base_ref
        self.calls = []

    def run(self, sha, *, base_ref=None, base_sha=None, label=""):
        base_ref = base_ref or self.base_ref
        run_id = f"run-{len(self.calls) + 1:03d}"
        status, log = RED, ""
        workdir = Path(tempfile.mkdtemp(dir=str(self.runs_dir), prefix="ci-"))
        try:
            out = _git(["clone", "--quiet", self.remote, str(workdir / "tree")])
            if out.returncode != 0:
                raise TrainRefused(f"the run {run_id} cannot clone: "
                                   f"{out.stderr.strip()[:300]}")
            tree = workdir / "tree"
            out = _git(["checkout", "--quiet", "--force", "--detach", sha], cwd=tree)
            if out.returncode != 0:
                raise TrainRefused(f"the run {run_id}: {sha[:12]} is not on the host")
            # The base ref points at the state the branch has after the merge
            # (R24: a base-ref test must fail there if it is going to).
            out = _git(["update-ref", f"refs/remotes/origin/{base_ref}", base_sha or sha],
                       cwd=tree)
            if out.returncode != 0:
                raise TrainRefused(f"the run {run_id} cannot set the base ref")
            proc = subprocess.run(self.command, cwd=str(tree), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace")
            status = GREEN if proc.returncode == 0 else RED
            log = (proc.stdout or "") + (proc.stderr or "")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        record = {"run_id": run_id, "sha": sha, "status": status, "log": log,
                  "base_ref": base_ref, "base_sha": base_sha or sha, "label": label}
        (self.runs_dir / f"{run_id}.json").write_text(
            json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
        self.calls.append(dict(record, command=list(self.command)))
        return RunState(run_id, sha, status, log)


class RemoteWriteLease:
    """One remote-write holder at a time (STO-2 owns the real one).

    The train refuses to land without a lease, and refuses when a second holder
    exists. The module STO-2 ships replaces this object; the calls stay.
    """

    def __init__(self):
        self.held_by = None

    def acquire(self, owner):
        if self.held_by is not None:
            return False
        self.held_by = owner
        return True

    def release(self, owner):
        if self.held_by == owner:
            self.held_by = None


def _call(target, name, *args, **kwargs):
    """Call a host/runner method; a missing or unreadable read refuses."""
    method = getattr(target, name, None)
    if not callable(method):
        raise TrainRefused(f"{type(target).__name__} cannot {name.replace('_', ' ')}")
    try:
        return method(*args, **kwargs)
    except HostUnreadable as exc:
        raise TrainRefused(f"{name}: {exc}")


def _is_test_path(path):
    normal = path.replace("\\", "/")
    return normal.startswith("tests/") or "/tests/" in normal


@dataclass
class Composition:
    items: List[Tuple[QueueEntry, str]] = field(default_factory=list)
    composed_sha: Optional[str] = None
    composed_tree: Optional[str] = None
    merges: List[dict] = field(default_factory=list)
    left_out: List[dict] = field(default_factory=list)
    dropped: List[dict] = field(default_factory=list)
    regeneration: Optional[str] = None
    red: Optional[str] = None

    @property
    def numbers(self):
        return [entry.number for entry, _head in self.items]


class MergeTrain:
    def __init__(self, host, runner, repo, base_ref, *, land=False, lease=None,
                 clock=time.time, derived_path=DERIVED_RULE_PATH, max_batches=8):
        self.host = host
        self.runner = runner
        self.repo = repo
        self.base_ref = base_ref
        self.land = bool(land)
        self.lease = lease
        self.clock = clock
        self.derived_path = derived_path
        self.max_batches = max_batches
        self.runs = 0
        self.pushes: List[dict] = []
        self.gone: set = set()          # ejected or left out of this run
        self.landed_numbers: set = set()

    # -- the pass ------------------------------------------------------

    def run(self, queue):
        """Run batches until nothing eligible lands; returns the report.

        `queue` is a callable returning QueueEntry objects, read at the start of
        every batch, so a PR that arrives while a batch composes joins the next.
        """
        report = {"base_ref": self.base_ref, "dry_run": not self.land, "batches": [],
                  "landed": [], "ejected": [], "pages": [], "refused": None,
                  "runs": 0, "pushes": [], "idle": []}
        try:
            for batch in range(1, self.max_batches + 1):
                record = self._batch(batch, queue, report)
                if record is None:
                    break
                if record.get("idle"):
                    report["idle"].append(record)
                    break
                report["batches"].append(record)
                if not self.land:
                    break
                if record.get("void"):
                    continue
                if not record["landed"]:
                    break
        except TrainRefused as exc:
            report["refused"] = str(exc)
        report["runs"] = self.runs
        report["pushes"] = list(self.pushes)
        return report

    def _batch(self, batch, queue, report):
        base_sha = _call(self.host, "read_head", self.base_ref)
        rules = read_derived(self.repo, base_sha, self.derived_path)
        entries = [entry for entry in queue() if entry.number not in self.gone]
        record = {"batch": batch, "base_ref": self.base_ref, "base_sha": base_sha,
                  "derived_rules": [rule.path for rule in rules], "prs": [],
                  "composed_sha": None, "composed_tree": None, "run": None,
                  "regeneration_commit": None, "landed": False, "void": False,
                  "void_reason": None, "ejects": [], "dropped_changes": [],
                  "merges": [], "readback": None, "pages": [], "dry_run": not self.land,
                  "would_merge": [], "intent": None, "attempts": []}
        eligible, record["prs"] = self._eligible(entries, base_sha)
        ordered = self._order(eligible, base_sha, record) if eligible else []
        if not ordered:
            record["note"] = "no eligible PR"
            record["idle"] = True
            return record
        remaining = ordered
        while remaining:
            composition = self._compose(remaining, base_sha, rules, record)
            record["composed_sha"] = composition.composed_sha
            record["composed_tree"] = composition.composed_tree
            record["merges"] = composition.merges
            record["dropped_changes"] = composition.dropped
            record["regeneration_commit"] = composition.regeneration
            record["would_merge"] = composition.numbers
            attempt = {"composed_sha": composition.composed_sha,
                       "composed_tree": composition.composed_tree,
                       "numbers": composition.numbers, "run_id": None, "status": None,
                       "red": composition.red}
            record["attempts"].append(attempt)
            if composition.left_out:
                # a PR left out at once is returned to its lane; it is not retried here
                for item in composition.left_out:
                    self.gone.add(item["number"])
                remaining = composition.items
                if not remaining:
                    record["note"] = "every PR was left out"
                    record["idle"] = True
                    return record
                continue
            red, state = composition.red, None
            head_ref = f"train/{self.base_ref.replace('/', '-')}-{batch}"
            if not red and self.land:
                self._publish(head_ref, composition.composed_sha, "batch")
                state = self._run_composed(composition.composed_sha, f"batch-{batch}")
                record["run"] = {"id": state.run_id, "sha": state.sha,
                                 "status": state.status, "log": state.log[-2000:]}
                if state.status == RED:
                    red = f"the composed run {state.run_id} is red"
                attempt["run_id"] = state.run_id
                attempt["status"] = state.status
            if red:
                index = self._bisect(remaining, base_sha, rules)
                remaining = self._eject(remaining, index, red,
                                        (state.log if state else "")[-4000:], record, report)
                continue
            if not self.land:
                return record
            self._land(record, composition, base_sha, batch, head_ref, report)
            return record
        record["note"] = record.get("note") or "every PR was ejected"
        if not record["merges"] and not record["ejects"]:
            record["idle"] = True
        return record

    # -- entry and order ----------------------------------------------

    def _eligible(self, entries, base_sha):
        eligible, rows = [], []
        for entry in entries:
            row = {"number": entry.number, "ref": entry.ref, "head_sha": None,
                   "entry_run": entry.entry_run, "decision": None}
            rows.append(row)
            if entry.ready_at > self.clock():
                row["decision"] = "held: not ready"
                continue
            head = _call(self.host, "read_head", entry.ref)
            row["head_sha"] = head
            if entry.head_sha and entry.head_sha != head:
                raise TrainRefused(f"PR {entry.number}: the host's head {head[:12]} is "
                                   f"not the named head {entry.head_sha[:12]}")
            self.repo.ensure(head)
            if self.repo.is_ancestor(head, base_sha):
                # already in the integration head: nothing of this PR is left to compose
                row["decision"] = "already merged"
                continue
            if not entry.entry_run:
                row["decision"] = "not entered: no entry run"
                continue
            state = _call(self.host, "read_run", entry.entry_run)
            row["entry_run_sha"] = state.sha
            row["entry_run_status"] = state.status
            if state.sha != head:
                row["decision"] = "not entered: the entry run is for another head"
                continue
            if state.status == RED:
                row["decision"] = "not entered: red on its own head"
                continue
            if not state.green:
                row["decision"] = f"not entered: run {state.status}"
                continue
            row["decision"] = "queued"
            eligible.append((entry, head))
        return eligible, rows

    def _order(self, eligible, base_sha, record):
        """Dependency depth, then ready time, then number (rule 2)."""
        by_number = dict((entry.number, (entry, head)) for entry, head in eligible)
        numbers = set(by_number)
        merged = {}

        def dep_merged(dep):
            if dep in merged:
                return merged[dep]
            answer = False
            if dep in by_number:
                head = by_number[dep][1]
                answer = self.repo.has_object(head) and self.repo.is_ancestor(head, base_sha)
            elif dep in self.landed_numbers:
                answer = True
            merged[dep] = answer
            return answer

        # drop PRs whose dependency is neither merged nor in the batch
        live = list(eligible)
        changed = True
        while changed:
            changed = False
            for item in list(live):
                entry = item[0]
                unmet = [dep for dep in entry.depends_on
                         if dep not in numbers and not dep_merged(dep)]
                if unmet:
                    live.remove(item)
                    changed = True
                    self._note(record, entry.number,
                               f"not composed: dependency {unmet[0]} is neither merged "
                               f"nor in the batch")
        if not live:
            return []

        def depth(entry, seen):
            if entry.number in seen:
                raise TrainRefused(f"dependency cycle at PR {entry.number}")
            seen = seen | {entry.number}
            levels = [depth(by_number[dep][0], seen) + 1
                      for dep in entry.depends_on if dep in numbers]
            return max(levels) if levels else 0

        ordered = sorted(live, key=lambda item: (depth(item[0], frozenset()),
                                                 item[0].ready_at, item[0].number))
        for entry, _head in ordered:
            self._note(record, entry.number, "composed")
        return ordered

    # -- composition ---------------------------------------------------

    def _compose(self, items, base_sha, rules, record):
        """Compose `items` onto `base_sha`, restarting after a left-out PR."""
        composition = Composition()
        live = list(items)
        declared = {self.derived_path} | {rule.path for rule in rules}
        while True:
            self.repo.reset(base_sha)
            composition.merges = []
            composition.dropped = []
            aborted = None
            for entry, head in live:
                self.repo.ensure(head)
                # the PR's own change, not its distance from a moved head:
                # compared against the head it forked from, a file the PR did
                # not touch is not a derived-file diff
                fork = self.repo.merge_base(base_sha, head)
                hit = sorted({path for _status, path in
                              self.repo.changed_paths(fork, head) if path in declared})
                if hit:
                    aborted = (entry, f"touches a declared derived path: {hit}",
                               "left out: touches a derived path")
                    break
                parent = self.repo.head()
                outcome = self.repo.merge(head, self._merge_message(entry, head))
                if not outcome.ok:
                    if entry.resolution is None:
                        aborted = (entry, f"conflict: {list(outcome.paths)}",
                                   "left out: conflict (no run spent)")
                        break
                    applied, note = True, ""
                    for path, side in (entry.resolution.take or {}).items():
                        self.repo.take_side(path, side)
                    if entry.resolution.patch:
                        applied, note = self.repo.apply_patch(entry.resolution.patch)
                    if not applied:
                        aborted = (entry, f"resolution did not apply: {note}",
                                   "left out: resolution did not apply")
                        break
                    ok, detail = self.repo.commit_resolution(
                        self._merge_message(entry, head))
                    if not ok:
                        aborted = (entry, f"resolution left conflicts: {detail}",
                                   "left out: unresolved conflict")
                        break
                    merge_sha = self.repo.head()
                    dropped = self.repo.dropped_changes(
                        self.repo.merge_base(parent, head), parent, head, merge_sha)
                    undeclared = [item for item in dropped
                                  if not str(entry.resolution.dropped.get(
                                      item["path"], "")).strip()]
                    if undeclared:
                        names = ", ".join(sorted({item["path"] for item in undeclared}))
                        raise TrainRefused(
                            f"PR {entry.number}: the hand resolution drops a change that "
                            f"is not declared: {names} (a lost change is named, or the "
                            f"batch stops)")
                    for item in dropped:
                        item["pr"] = entry.number
                        composition.dropped.append(item)
                    composition.merges.append({"number": entry.number, "head": head,
                                               "merge": merge_sha,
                                               "hand_resolved": True})
                    continue
                composition.merges.append({"number": entry.number, "head": head,
                                           "merge": self.repo.head(),
                                           "hand_resolved": False})
            if aborted is None:
                break
            entry, reason, decision = aborted
            composition.left_out.append({"number": entry.number, "reason": reason})
            self._note(record, entry.number, decision)
            live = self._drop_dependents(live, {entry.number}, record, prefix="left out")
            composition.items = live
            if not live:
                composition.composed_sha = self.repo.head()
                composition.composed_tree = self.repo.tree()
                return composition
        composition.items = live
        composition.composed_sha = self.repo.head()
        composition.composed_tree = self.repo.tree()
        red, regeneration = self._derived(rules)
        composition.regeneration = regeneration
        if red:
            composition.red = red
            return composition
        dirty = self.repo.status_paths()
        if dirty:
            raise TrainRefused(f"the composed tree is not clean: {dirty}")
        composition.composed_sha = self.repo.head()
        composition.composed_tree = self.repo.tree()
        return composition

    def _drop_dependents(self, items, gone, record, prefix="ejected"):
        """Remove `gone` and every PR that declared a dependency on it, transitively."""
        keep = list(items)
        victims = set(gone)
        while True:
            removed = [(entry, head) for entry, head in keep
                       if entry.number in victims
                       or any(dep in victims for dep in entry.depends_on)]
            if not removed:
                break
            for entry, _head in removed:
                keep = [item for item in keep if item[0].number != entry.number]
                if entry.number not in gone:
                    self._note(record, entry.number,
                               f"{prefix}: depends on "
                               f"{sorted(victims & set(entry.depends_on))}")
            victims |= {entry.number for entry, _head in removed}
        return keep

    def _derived(self, rules):
        """Regenerate, commit once, verify clean; returns (red reason, commit)."""
        if not rules:
            return None, None
        commit = None
        for rule in rules:
            code, out = self.repo.run_command(rule.command)
            if code != 0:
                return (f"the derived command for {rule.path} failed: "
                        f"{out.strip()[-300:]}", None)
            allowed = set(rule.outputs)
            outside = [path for path in self.repo.status_paths() if path not in allowed]
            if outside:
                return (f"regeneration of {rule.path} wrote outside its declared "
                        f"outputs: {outside}", None)
            dirty = [path for path in self.repo.status_paths() if path in allowed]
            if not rule.regenerate:
                if dirty:
                    return f"{rule.path} differs from its regeneration", None
                continue
            if dirty:
                commit = self.repo.commit_all(
                    f"train: regenerate {', '.join(sorted(dirty))}")
        for rule in rules:
            code, out = self.repo.run_command(rule.command)
            if code != 0:
                return (f"the derived command for {rule.path} failed on re-run: "
                        f"{out.strip()[-300:]}", None)
            if self.repo.status_paths():
                return (f"{rule.path} differs from its regeneration after the "
                        f"regeneration commit", None)
        return None, commit

    # -- run and bisect ------------------------------------------------

    def _run_composed(self, sha, label):
        if sha is None:
            raise TrainRefused("no composed head to run")
        state = _call(self.runner, "run", sha, base_ref=self.base_ref, base_sha=sha,
                      label=label)
        if state is None:
            raise TrainRefused(f"the run for {sha[:12]} is missing")
        if state.sha != sha:
            raise TrainRefused(f"run {state.run_id} is for {state.sha[:12]}, not the "
                               f"composed {sha[:12]}: a union without its own run")
        self.runs += 1
        host_state = _call(self.host, "read_run", state.run_id)
        if host_state.sha != sha:
            raise TrainRefused(f"the host's run {host_state.run_id} is for "
                               f"{host_state.sha[:12]}")
        if host_state.status != state.status:
            raise TrainRefused(f"run {state.run_id}: the host says "
                               f"{host_state.status!r}, the runner said {state.status!r}")
        if host_state.status not in (GREEN, RED):
            raise TrainRefused(f"run {state.run_id} is {host_state.status!r}: never success")
        return host_state

    def _publish(self, ref, sha, kind):
        """Push a composed head to the host; the only push the train makes."""
        if sha is None:
            raise TrainRefused("no composed head to publish")
        self.pushes.append({"ref": ref, "sha": sha, "kind": kind})
        self.repo.push(ref, sha, f"train: composed {kind} {sha[:12]}")

    def _prefix_green(self, items, base_sha, rules, record):
        composition = self._compose(items, base_sha, rules, record)
        if composition.left_out or composition.red:
            return False
        self._publish(f"train/{self.base_ref.replace('/', '-')}-probe",
                      composition.composed_sha, "probe")
        state = self._run_composed(composition.composed_sha, "probe")
        return state.status == GREEN

    def _bisect(self, items, base_sha, rules):
        """The 1-based index of the first prefix that is not green."""
        low, high = 0, len(items)
        probe_record = {"prs": []}
        while high - low > 1:
            mid = (low + high) // 2
            if self._prefix_green(items[:mid], base_sha, rules, probe_record):
                low = mid
            else:
                high = mid
        return high

    # -- ejection ------------------------------------------------------

    def _eject(self, items, index, reason, log, record, report):
        index = max(1, min(index, len(items)))
        victim, head = items[index - 1]
        changed = self._test_paths(head, record)
        entry = {"number": victim.number, "head_sha": head, "reason": reason,
                 "log": log, "changed_test_files": changed,
                 "carries_test_change": bool(changed), "index": index}
        record["ejects"].append(entry)
        report["ejected"].append(entry)
        self._note(record, victim.number, f"ejected: {reason}")
        self.gone.add(victim.number)
        before = {item[0].number for item in items}
        kept = self._drop_dependents(items, {victim.number}, record)
        for number in sorted(before - {item[0].number for item in kept} - {victim.number}):
            self.gone.add(number)
            dep = {"number": number, "head_sha": dict(
                       (item[0].number, item[1]) for item in items)[number],
                   "reason": f"depends on the ejected PR {victim.number}",
                   "log": "", "changed_test_files": [], "carries_test_change": False,
                   "index": sorted(before).index(number) + 1}
            record["ejects"].append(dep)
            report["ejected"].append(dep)
        return kept

    def _test_paths(self, head, record):
        base_sha = record.get("base_sha")
        if not base_sha:
            return []
        try:
            base = self.repo.merge_base(base_sha, head)
            return sorted({path for _status, path in self.repo.changed_paths(base, head)
                           if _is_test_path(path)})
        except TrainRefused:
            return []

    # -- landing -------------------------------------------------------

    def _land(self, record, composition, base_sha, batch, head_ref, report):
        if self.lease is None:
            raise TrainRefused("no remote-write holder: the train does not land "
                               "without one")
        owner = f"train:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        if not self.lease.acquire(owner):
            raise TrainRefused("the remote-write holder is busy")
        try:
            intent = (f"bvh:merge-{self.base_ref}-{batch}-"
                      f"{(composition.composed_sha or '')[:12]}")
            record["intent"] = intent
            body = self._pr_body(record, composition, intent)
            number = _call(self.host, "open_pr", head_ref, self.base_ref,
                           f"Train batch {batch} onto {self.base_ref}", body)
            state_pr = _call(self.host, "open_pr_state", number)
            if state_pr.head_sha != composition.composed_sha:
                raise TrainRefused(f"the batch PR {number} is for "
                                   f"{state_pr.head_sha[:12]}, not the tested "
                                   f"{composition.composed_sha[:12]}")
            record["batch_pr"] = number
            try:
                _call(self.host, "merge", number,
                      expected_head=composition.composed_sha,
                      expected_base=base_sha,
                      message=f"{intent}: merge batch {batch}\n\n{body}")
            except BaseMoved as exc:
                record["void"] = True
                record["void_reason"] = str(exc)
                record["pages"].append(f"batch {batch}: void, {exc}")
                report["pages"].append(record["pages"][-1])
                return
            new_head = _call(self.host, "read_head", self.base_ref)
            tree = _call(self.host, "tree_of", new_head)
            record["readback"] = {"head": new_head, "tree": tree}
            if tree != composition.composed_tree:
                # The host cannot refuse a moved base; the read-back is the page.
                record["pages"].append(
                    f"batch {batch}: the integration tree is not the tested tree "
                    f"({tree[:12]} != {composition.composed_tree[:12]})")
                report["pages"].append(record["pages"][-1])
                record["landed"] = False
                return
            record["landed"] = True
            self.landed_numbers |= set(composition.numbers)
            report["landed"].append(composition.numbers)
        finally:
            self.lease.release(owner)

    def _merge_message(self, entry, head):
        # 4.3a default 7: the remote write key names the intent in the commit
        return (f"train: compose PR #{entry.number} ({head[:12]})\n\n"
                f"bvh:merge-pr-{entry.number}")

    def _pr_body(self, record, composition, intent):
        lines = [intent, "",
                 f"Composed on `{record['base_sha']}` from "
                 f"{len(composition.merges)} PR(s).", "", "| PR | head |", "|---|---|"]
        for merge in composition.merges:
            lines.append(f"| #{merge['number']} | `{merge['head']}` |")
        if composition.regeneration:
            lines.append(f"\nRegeneration commit `{composition.regeneration}`.")
        for drop in composition.dropped:
            lines.append(f"\nHand resolution dropped `{drop['path']}` "
                         f"({drop['side']} side, PR {drop['pr']}).")
        return "\n".join(lines)

    @staticmethod
    def _note(record, number, text):
        for row in record["prs"]:
            if row["number"] == number:
                row["decision"] = text
                return


# ---------------------------------------------------------------------------
# CLI. `--land` is the only way to push, open or merge; the default is a dry
# run that prints what it would land.
# ---------------------------------------------------------------------------

def _load_queue(path):
    doc = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    entries = doc.get("prs") if isinstance(doc, dict) else None
    if not isinstance(entries, list) or not entries:
        raise TrainRefused(f"{path}: no 'prs' list")
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or "number" not in entry or "ref" not in entry:
            raise TrainRefused(f"{path}: a queue entry has no number/ref")
        resolution = entry.get("resolution")
        parsed = None
        if resolution is not None:
            if not isinstance(resolution, dict):
                raise TrainRefused(f"{path}: PR {entry['number']}: resolution is not "
                                   f"an object")
            parsed = Resolution(patch=resolution.get("patch"),
                                dropped=dict(resolution.get("dropped") or {}))
        out.append(QueueEntry(
            number=int(entry["number"]), ref=str(entry["ref"]),
            depends_on=tuple(int(dep) for dep in entry.get("depends_on") or ()),
            ready_at=float(entry.get("ready_at") or 0),
            entry_run=entry.get("entry_run"), head_sha=entry.get("head_sha"),
            resolution=parsed))
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remote", required=True, help="bare repository to compose on")
    parser.add_argument("--work", required=True, help="scratch directory for the train")
    parser.add_argument("--queue", required=True, help="queue JSON")
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--run-cmd", required=True,
                        help="the stub CI command, split like a shell command line")
    parser.add_argument("--runs", default=None, help="where run records are written")
    parser.add_argument("--record", default=None, help="where the batch record is written")
    parser.add_argument("--land", action="store_true",
                        help="push, open the batch PR and merge; without it, dry run")
    args = parser.parse_args(argv)

    runs_dir = Path(args.runs or (Path(args.work) / "runs"))
    repo = ScratchRepo(args.remote, Path(args.work) / "scratch")
    host = LocalGitHost(args.remote, runs_dir=runs_dir, base_ref=args.base_ref)
    runner = LocalRunHost(args.remote, runs_dir, shlex.split(args.run_cmd),
                          base_ref=args.base_ref)
    train = MergeTrain(host, runner, repo, args.base_ref, land=args.land,
                       lease=RemoteWriteLease() if args.land else None)
    entries = _load_queue(args.queue)
    report = train.run(lambda: entries)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.record:
        Path(args.record).write_text(text, encoding="utf-8")
    print(text)
    if report["refused"]:
        return 2
    if any(batch.get("void") or batch.get("pages") for batch in report["batches"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
