#!/usr/bin/env python3
"""seed_runner — a control counts only when its own seed fails in the real pipeline.

CTL-1 (5 #14, plan R10/R11; the step scope's "Risks and your part"): a control
counts when its seed — the deliberately bad input its own acceptance test feeds
it — fails through the **shipped entry point** with the **expected code**, and
its clean twin passes on the same entry point. There is no separate seed corpus.

For each registered control this runner:

  1. refuses a control whose entry point is not the shipped CLI
     (`entry_point_not_shipped`: `-c`, `-m`, or a module with no `__main__`
     guard), or whose acceptance test is missing;
  2. builds a temporary tree with the seeded violation and runs the entry point
     in it: the exit code and the refusal code must be the expected ones
     (`seed_passed_on_violation` when the violation passes — a broken seed is
     not live; `expected_code_mismatch` when the code is another one);
  3. runs the same entry point on the clean twin: it must succeed
     (`clean_twin_failed`), so a control that refuses everything is not live
     either;
  4. runs the control's own acceptance test (the seed *is* that test, R10).

Then the **inert set** (plan: "inert set frozen before run, tolerance 0"): the
controls that are not live must equal `docs/controls/inert.json` exactly. The
freeze is read *before* the run, re-read *after* it, and a freeze that changed
mid-run refuses — so a control cannot turn inert quietly, and the frozen list
shrinks only by a reviewed commit that removes an entry.

Stdlib only, Python 3.10.

CLI:
  python core/seed_runner.py --all
  python core/seed_runner.py --only ctl-2-input-empty --json
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-1-seed-passes-on-violation",
    "ctl-1-clean-twin-fails",
    "ctl-1-entry-point-not-shipped",
    "ctl-1-acceptance-test-fails",
    "ctl-1-inert-unfrozen",
    "ctl-1-inert-stale",
    "ctl-1-freeze-unreadable",
)

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import control_registry  # noqa: E402
import gate_base  # noqa: E402

FREEZE_SCHEMA = "bvh.inert-freeze/1"
FREEZE_PATH = "docs/controls/inert.json"
SEED_TIMEOUT = 120
ACTIVE_ENV = "BVH_SEED_RUNNER_ACTIVE"
LONG_PREFIX = "\\\\?\\"


class SeedRefused(RuntimeError):
    """The runner refuses to run at all (not a per-control verdict)."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


@dataclass
class ControlResult:
    id: str
    state: str
    live: bool = False
    seed: str = None
    twin: str = None
    at_test: str = None
    reason: str = None
    detail: str = ""

    def as_dict(self):
        return {"id": self.id, "state": self.state, "live": self.live,
                "seed": self.seed, "twin": self.twin, "at": self.at_test,
                "reason": self.reason, "detail": self.detail}


@dataclass
class RunReport:
    results: tuple = ()
    frozen: tuple = ()
    freeze_path: str = ""
    registry_path: str = ""
    problems: list = field(default_factory=list)
    code: str = None

    def live(self):
        return [row for row in self.results if row.live]

    def inert(self):
        return [row.id for row in self.results if not row.live]

    def ok(self):
        return self.code is None and not self.problems

    def as_dict(self):
        counts = {"controls": len(self.results), "live": len(self.live()),
                  "inert": len(self.inert()),
                  "seed_failed": sum(1 for row in self.results
                                     if row.seed not in (None, "ok")),
                  "twin_failed": sum(1 for row in self.results
                                     if row.twin not in (None, "ok")),
                  "at_failed": sum(1 for row in self.results
                                   if row.at_test not in (None, "ok"))}
        report = {"ok": self.ok(), "code": self.code,
                  "registry": self.registry_path, "freeze": self.freeze_path,
                  "inert_frozen": list(self.frozen),
                  "problems": list(self.problems)}
        report.update(counts)
        report["results"] = [row.as_dict() for row in self.results]
        return report


def substitute(argv, root, tree):
    """`{repo}` and `{tree}` are the only placeholders a seed may use."""
    long_tree = tree if tree.startswith(LONG_PREFIX) else LONG_PREFIX + os.path.abspath(tree)
    return [str(item).replace("{repo}", root).replace("{tree}", str(tree))
            .replace("{long}", long_tree) for item in argv]


def _parents(path):
    parents = []
    current = os.path.dirname(str(path))
    while current and not os.path.isdir(current):
        parents.append(current)
        current = os.path.dirname(current)
    return parents


def write_file(path, data):
    """Write one seed file, using the long-path prefix when the path needs it."""
    text = str(path)
    target = text
    if os.name == "nt" and len(text) >= gate_base.MAX_PATH:
        target = text if text.startswith(LONG_PREFIX) else LONG_PREFIX + os.path.abspath(text)
    for parent in _parents(target):
        prefixed = (parent if parent.startswith(LONG_PREFIX) or os.name != "nt"
                    else (LONG_PREFIX + os.path.abspath(parent)
                          if len(parent) >= gate_base.MAX_PATH else parent))
        os.makedirs(prefixed, exist_ok=True)
    mode = "wb" if isinstance(data, (bytes, bytearray)) else "w"
    if mode == "wb":
        with open(target, mode) as handle:
            handle.write(bytes(data))
    else:
        with open(target, mode, encoding="utf-8") as handle:
            handle.write(data)


def build_tree(workdir, spec):
    """One temporary tree holding the seeded input; returns its path."""
    tree = os.path.abspath(str(workdir))
    if os.path.exists(tree):
        shutil.rmtree(tree, ignore_errors=True)
    os.makedirs(tree, exist_ok=True)
    if spec.get("git_init"):
        # A hook control needs a repository git itself accepts; the seed creates
        # one in its own temp tree, never in the checkout.
        run = subprocess.run(["git", "init", "-q", tree], capture_output=True,
                             text=True, timeout=120)
        if run.returncode != 0:
            raise SeedRefused("seed_git_init_failed",
                              (run.stdout + run.stderr).strip()[-300:])
    for name in spec.get("dirs") or ():
        write_file(os.path.join(tree, name, ".keep"), "")
    for name, text in (spec.get("files") or {}).items():
        write_file(os.path.join(tree, name), text)
    for name, data in (spec.get("files_bytes") or {}).items():
        write_file(os.path.join(tree, name), bytes(data))
    return tree


def _run(argv, cwd, timeout):
    env = dict(os.environ)
    env[ACTIVE_ENV] = "1"
    try:
        run = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                             timeout=timeout, env=env,
                             encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return None, "", "", "timeout"
    except OSError as exc:
        return None, "", f"{type(exc).__name__}: {exc}", "oserror"
    return run.returncode, run.stdout or "", run.stderr or "", None


def refusal_code(stdout, stderr):
    """The first JSON object on stdout that carries a code, else a text scan."""
    text = stdout or ""
    for candidate in [text] + list(reversed(text.splitlines())):
        candidate = candidate.strip()
        if not candidate.startswith("{"):
            continue
        try:
            document = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(document, dict) and document.get("code"):
            return str(document["code"])
    for line in (stderr or "").splitlines():
        if line.strip().startswith("{"):
            try:
                document = json.loads(line)
            except ValueError:
                continue
            if isinstance(document, dict) and document.get("code"):
                return str(document["code"])
    return None


def _expectation_problem(spec, label, exit_code, stdout, stderr, problem):
    if problem == "timeout":
        return (f"{label}_timeout", f"{label} did not finish in {SEED_TIMEOUT}s")
    if problem == "oserror":
        return (f"{label}_error", stderr.strip()[-300:])
    expected_exit = spec.get("expect_exit", 0)
    if exit_code != expected_exit:
        return (f"{label}_exit_mismatch",
                f"expected exit {expected_exit}, got {exit_code}: "
                f"{(stdout + stderr).strip()[-300:]}")
    want = spec.get("expect_code")
    if want:
        found = refusal_code(stdout, stderr)
        if found != want:
            return ("expected_code_mismatch",
                    f"{label}: expected code {want!r}, found {found!r}")
    text = spec.get("expect_text")
    if text and text not in (stdout + stderr):
        return (f"{label}_text_missing", f"{label}: {text!r} not in the output")
    return None


def run_control(entry, root, workdir, run_at_tests=True):
    """Run one control's seed, twin and acceptance test; never raises."""
    result = ControlResult(entry.id, entry.state)
    problem = control_registry.entry_point_problem(entry.data, root)
    if problem is not None:
        result.reason, result.detail = problem
        return result
    problem = control_registry.acceptance_test_problem(entry.data, root)
    if problem is not None:
        result.reason, result.detail = problem
        return result
    if entry.state == "deferred":
        owner = entry.data.get("owner_step") or "an unrecorded step"
        result.reason = f"deferred:{owner}"
        result.detail = entry.data.get("defer_reason", "")
        return result
    base = os.path.join(os.path.abspath(workdir), entry.id)
    seed = entry.seed
    tree = build_tree(os.path.join(base, "seed"), seed)
    argv = substitute(seed.get("argv") or entry.entry_point, root, tree)
    exit_code, stdout, stderr, problem = _run(argv, tree, SEED_TIMEOUT)
    if problem == "timeout":
        result.seed = result.reason = "seed_timeout"
        result.detail = f"the seed did not finish in {SEED_TIMEOUT}s"
        return result
    if problem is not None:
        result.seed = result.reason = "seed_error"
        result.detail = stderr.strip()[-300:]
        return result
    if exit_code == 0:
        # A broken seed: the violation went through, so nothing is proved.
        result.seed = result.reason = "seed_passed_on_violation"
        result.detail = "the seeded violation passed, so the control is not live"
        return result
    failure = _expectation_problem(seed, "seed", exit_code, stdout, stderr, None)
    if failure is not None:
        result.seed = failure[0]
        result.reason, result.detail = failure
        return result
    result.seed = "ok"

    twin = entry.twin
    twin_tree = build_tree(os.path.join(base, "twin"), twin)
    twin_argv = substitute(twin.get("argv") or entry.entry_point, root, twin_tree)
    exit_code, stdout, stderr, problem = _run(twin_argv, twin_tree, SEED_TIMEOUT)
    failure = _expectation_problem(twin, "twin", exit_code, stdout, stderr, problem)
    if failure is not None:
        result.twin = "clean_twin_failed"
        result.reason = "clean_twin_failed"
        result.detail = failure[1]
        return result
    result.twin = "ok"

    if run_at_tests:
        match = control_registry.TEST_PATTERN.match(entry.acceptance_test)
        tests_dir = os.path.dirname(os.path.join(root, *match.group("path").split("/")))
        dotted = ".".join([os.path.basename(match.group("path"))[:-3],
                           match.group("cls"), match.group("method")])
        exit_code, stdout, stderr, problem = _run(
            [sys.executable, "-m", "unittest", dotted], tests_dir, SEED_TIMEOUT)
        if problem is not None or exit_code != 0:
            result.at_test = "acceptance_test_failed"
            result.reason = "acceptance_test_failed"
            result.detail = (stdout + stderr).strip()[-600:]
            return result
        result.at_test = "ok"
    result.live = True
    return result


def load_freeze(path):
    """(ids, digest) of the frozen inert set; a missing or odd file is refused."""
    source = gate_base.Source("freeze", str(path), kind="json-object")
    document = gate_base.read_required([source]).value("freeze")
    if document.get("schema") != FREEZE_SCHEMA:
        raise SeedRefused("freeze_shape",
                          f"schema must be {FREEZE_SCHEMA!r}, found "
                          f"{document.get('schema')!r}")
    controls = document.get("controls")
    if not isinstance(controls, list):
        raise SeedRefused("freeze_shape", "controls must be an array")
    ids = []
    for row in controls:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise SeedRefused("freeze_shape", f"{row!r} names no control id")
        for field_name in ("reason", "owner"):
            if not isinstance(row.get(field_name), str) or not row[field_name]:
                raise SeedRefused("freeze_shape",
                                  f"{row['id']!r} has no {field_name}")
        ids.append(row["id"])
    return tuple(sorted(ids)), _digest(ids)


def _digest(ids):
    return hashlib.sha256("\n".join(sorted(set(ids))).encode("utf-8")).hexdigest()


def freeze_path_for(root, path=None):
    if path is None:
        return os.path.join(os.path.abspath(root), *FREEZE_PATH.split("/"))
    return path if os.path.isabs(path) else os.path.join(os.path.abspath(root), path)


def run(root, registry=None, freeze=None, workdir=None, run_at_tests=True,
        only=None, allow_nested=False):
    """Run every registered control's seed and compare the inert set."""
    root = os.path.abspath(root)
    entries, _notes = control_registry.load(root, registry)
    registry_file = control_registry.registry_path(root, registry)
    freeze_file = freeze_path_for(root, freeze)
    frozen, digest_before = load_freeze(freeze_file)
    if run_at_tests and not allow_nested and os.environ.get(ACTIVE_ENV):
        raise SeedRefused("seed_runner_recursion",
                          "a seed runner inside a seed runner would run its own "
                          "acceptance tests again")
    report = RunReport(frozen=frozen, freeze_path=freeze_file,
                       registry_path=registry_file)
    keep = workdir is not None
    workdir = workdir or tempfile.mkdtemp(prefix="bvh-seeds-")
    try:
        selected = [entry for entry in entries
                    if not only or entry.id in set(only)]
        results = [run_control(entry, root, workdir, run_at_tests=run_at_tests)
                   for entry in selected]
    finally:
        if not keep:
            shutil.rmtree(workdir, ignore_errors=True)
    report.results = tuple(results)

    inert = set(report.inert())
    unfrozen = sorted(inert - set(frozen))
    stale = sorted(set(frozen) - inert)
    for control in unfrozen:
        report.problems.append({"code": "inert_unfrozen", "id": control,
                                "detail": "not live and not in the frozen inert set"})
    for control in stale:
        report.problems.append({"code": "inert_stale", "id": control,
                                "detail": "frozen as inert but live now; the freeze "
                                          "shrinks by a reviewed commit"})
    _frozen_after, digest_after = load_freeze(freeze_file)
    if digest_after != digest_before:
        report.problems.append({"code": "freeze_changed_during_run",
                                "detail": "the inert set changed while the seeds ran"})

    failed = [row for row in results if not row.live and not
              str(row.reason or "").startswith("deferred:")]
    if unfrozen:
        # The inert set grew: that is the freeze's answer, before any one seed's.
        report.code = "inert_unfrozen"
    elif failed:
        report.code = failed[0].reason
    elif stale:
        report.code = "inert_stale"
    elif digest_after != digest_before:
        report.code = "freeze_changed_during_run"
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run every control's seed.")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--root", default=os.path.join(_HERE, os.pardir))
    parser.add_argument("--registry", default=None)
    parser.add_argument("--freeze", default=None)
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--no-at-tests", action="store_true")
    parser.add_argument("--allow-nested", action="store_true",
                        help="a seed that runs one nested runner on its own tree")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    if not args.all and not args.only:
        parser.error("--all or --only is required")
    try:
        report = run(args.root, registry=args.registry, freeze=args.freeze,
                     workdir=args.workdir, run_at_tests=not args.no_at_tests,
                     only=args.only or None, allow_nested=args.allow_nested)
    except (SeedRefused, control_registry.RegistryRefused,
            gate_base.InputRefused) as exc:
        document = {"ok": False, "code": getattr(exc, "code", type(exc).__name__),
                    "detail": getattr(exc, "detail", str(exc))}
        problems = getattr(exc, "problems", ())
        if problems:
            document["problems"] = list(problems)
        print(json.dumps(document, indent=2))
        return 1
    document = report.as_dict()
    print(json.dumps(document, indent=2))
    return 0 if document["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
