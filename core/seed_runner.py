#!/usr/bin/env python3
"""seed_runner — a control counts only when its own seed fails in the real pipeline.

CTL-1 (5 #14, plan R10/R11). A control counts when its seed — the deliberately
bad input its own acceptance test feeds it — fails through the **shipped entry
point** with the **expected code**, and its clean twin passes on the same entry
point. There is no separate seed corpus, and nothing here is taken on faith:

  * the command is always `sys.executable` + **the registered, repository-owned
    entry point** + the seed's `args`. A seed cannot supply its own `argv`, and
    an entry point under the seed's own tree is refused by the registry;
  * a **traceback is never the expected failure**, whatever text it prints: a
    seed whose output carries `Traceback (most recent call last)` is
    `seed_traceback`, not a refusal;
  * the seed must name an **exact code** and the refusal report must carry it;
    `expect_text` is an additional check, never the only one;
  * the **clean twin exits 0** and its inputs differ from the seed's
    (`twin_not_distinct` at registry level);
  * the control's own **acceptance test** must pass: a skipped test, an expected
    failure, an unexpected success, zero tests collected or a failure are each
    their own refusal.

Then the **inert set** ("inert set frozen before run, tolerance 0"): the controls
that are not live must equal `docs/controls/inert.json` exactly. The freeze is
read before the run, re-read after it, and a freeze that changed mid-run refuses.

Stdlib only, Python 3.10.

CLI:
  python core/seed_runner.py --all
  python core/seed_runner.py --only ctl-2-input-empty --json
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import control_registry  # noqa: E402
import gate_base  # noqa: E402
import skill_pins  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-1-seed-passes-on-violation",
    "ctl-1-clean-twin-fails",
    "ctl-1-entry-point-not-shipped",
    "ctl-1-acceptance-test-fails",
    "ctl-1-acceptance-test-skipped",
    "ctl-1-seed-traceback",
    "ctl-1-seed-code-missing",
    "ctl-1-inert-unfrozen",
    "ctl-1-inert-stale",
    "ctl-1-only-unknown", "ctl-1-freeze-unreadable",
)

FREEZE_SCHEMA = "bvh.inert-freeze/1"
FREEZE_PATH = "docs/controls/inert.json"
# A seed's start makes three real pushes (the probe: a bad commit under a
# clean tip, the second family, the clean twin), so a launcher seed costs
# 80-95 s on a loaded workstation and a fraction of that on a runner. The
# limit is here for a hang, not for a cost (r50).
SEED_TIMEOUT = 300
ACTIVE_ENV = "BVH_SEED_RUNNER_ACTIVE"
LONG_PREFIX = "\\\\?\\"
TRACEBACK = "Traceback (most recent call last)"
# A refusal report is one JSON object; this is the only place a code is read.
CODE_IN_JSON = re.compile(r'"code"\s*:\s*"([^"]+)"')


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


def command(entry, root, tree, args=()):
    """The one command a seed runs: this interpreter, the registered entry point."""
    argv = entry.entry_point
    target = argv[1].replace("{repo}", os.path.abspath(root))
    resolved = (target if os.path.isabs(target)
                else os.path.join(os.path.abspath(root), target))
    return [sys.executable, os.path.normpath(resolved), *argv[2:], *(args or ())]


def substitute(argv, root, tree):
    """`{repo}`, `{tree}` and `{long}` in an argument: the seed's own inputs only."""
    long_tree = tree if tree.startswith(LONG_PREFIX) else LONG_PREFIX + os.path.abspath(tree)
    return [str(item).replace("{repo}", os.path.abspath(root))
            .replace("{tree}", str(tree)).replace("{long}", long_tree)
            for item in argv]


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
    if isinstance(data, (bytes, bytearray)):
        with open(target, "wb") as handle:
            handle.write(bytes(data))
    else:
        # newline="" keeps a seed file byte-exact: a fixture digest is computed
        # over the bytes written, never over a CRLF translation of them.
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(data)


def _observed_lock(environ=None):
    """A `versions.lock.json` naming what this machine states (r49).

    The plant step for a clean twin of a command that measures: the command reads
    the machine, and the lock is the machine's own answer — never a reading a
    seed typed. `environ` carries the seed's `paths` (the roots the child will
    read), so the lock states what the child's own run observes. A component this
    runner cannot read is a named refusal: a twin built over an unreadable
    machine would pass on a lie.
    """
    import preflight
    seen = preflight.observe_all(environ)
    licences = {"kimi_code": "proprietary", "superpowers": "MIT",
                "gitleaks": "MIT", "python": "PSF-2.0"}
    problems = [name for name in preflight.REQUIRED
                if not isinstance(seen.get(name), dict) or seen[name].get("error")]
    if problems:
        raise SeedRefused(
            "seed_measured_unreadable",
            "this machine cannot state %s: %s"
            % (", ".join(problems),
               "; ".join("%s: %s" % (name, (seen.get(name) or {}).get("error"))
                         for name in problems)))
    body = {"schema": preflight.SCHEMA, "components": {}}
    for name in preflight.REQUIRED:
        body["components"][name] = {
            "version": str(seen[name]["version"]),
            "licence": licences[name],
            "sha256": seen[name].get("sha256")}
    return json.dumps(body, indent=2, sort_keys=True) + "\n"


# A seed that plants its own machine (L-3): the versions its kimi_home, plugin
# manifest and gitleaks answer. Invented, and measured by the ship's own
# observers; nothing here reads the host's desktop app, plugin or C:\Tools.
SEED_MACHINE = {"kimi_code": "9.9.1", "superpowers": "9.9.2",
                "gitleaks": "9.9.3"}


def _plant_machine(tree, paths):
    """The seed's own kimi_home, plugin manifest and gitleaks under its tree.

    A command that measures (`preflight.observe_all`) reads the roots in its
    environment. A seed's `paths` moves those roots into the seed's tree, so the
    tree must hold what the roots name: an invented host instance, an invented
    plugin manifest and a `gitleaks.cmd` that answers `version` and `--version`
    as the real program does (the bare number, and the name with it). The seed
    then measures **this** machine, and a clean runner (no desktop app, no
    plugin, no `C:\\Tools`) needs nothing installed. A file already seeded keeps
    its bytes. Returns the environment the roots resolve in.
    """
    env = dict(os.environ)
    for key, folder in (paths or {}).items():
        env["BVH_PATH_" + key.upper()] = os.path.join(tree, *folder.split("/"))
    if "kimi_home" in (paths or {}):
        home = Path(env["BVH_PATH_KIMI_HOME"])
        instances = home / "server" / "instances"
        if not (instances.is_dir() and any(instances.glob("*.json"))):
            write_file(instances / "seed.json",
                       json.dumps({"host_version": SEED_MACHINE["kimi_code"],
                                   "heartbeat_at": 1}, sort_keys=True) + "\n")
    if "skills" in (paths or {}):
        manifest = skill_pins.manifest_path(env["BVH_PATH_SKILLS"])
        if not manifest.is_file():
            write_file(manifest, json.dumps(
                {"version": SEED_MACHINE["superpowers"]}, sort_keys=True) + "\n")
    if "tools" in (paths or {}):
        tool = Path(env["BVH_PATH_TOOLS"]) / "gitleaks.cmd"
        if not tool.is_file():
            version = SEED_MACHINE["gitleaks"]
            write_file(tool,
                       "@echo off\r\n"
                       "if \"%~1\"==\"version\" (echo " + version + ") else "
                       "(echo gitleaks version " + version + ")\r\n"
                       "@exit /b 0\r\n")
    return env


def build_tree(workdir, spec, root=None):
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
    # A seed cannot spell a repository file's bytes a second time: `files_from`
    # names one, repo-relative, and the tree gets its bytes as they are (46).
    # 47: no repository root, no `files_from` — there is no "." to fall back to.
    if spec.get("files_from") and not root:
        raise SeedRefused("files_from_no_root",
                          "a seed that names repository files needs the "
                          "repository root; none was given")
    for name, source in (spec.get("files_from") or {}).items():
        with open(os.path.join(root, *str(source).split("/")), "rb") as fh:
            # 49: one spelling, LF: the same bytes the row's digest is over, and
            # a sh script that runs on Linux
            write_file(os.path.join(tree, name),
                       control_registry.lf_bytes(fh.read()))
    # r49: the plant step may *measure* what it writes -- a versions lock naming
    # the machine its `paths` name, so a clean twin of a command that measures
    # needs no typed reading. L-3: the same `paths` plant the machine itself (the
    # host instance, the plugin manifest, a gitleaks that answers), so the seed
    # measures its own tree and never the workstation. The tree was just rebuilt,
    # so a second run writes it once more.
    machine = _plant_machine(tree, spec.get("paths") or {})
    for name, kind in (spec.get("measured") or {}).items():
        if kind != "observed_lock":                      # registry refuses it first
            raise SeedRefused("seed_measured_unknown",
                              "%s: unknown measured kind %r" % (name, kind))
        # the roots the child's run will read: the seed's own `paths`, moved into
        # the tree exactly as `_run` moves them, so the lock states that machine
        env = dict(machine)
        path = os.path.join(tree, name)
        body = {}
        if os.path.isfile(path):
            # a seeded lock keeps every key but its components: the pins table a
            # child's own run reads stays, and only the machine's answer is new
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    seeded = json.load(handle)
            except (OSError, ValueError):
                seeded = None
            if isinstance(seeded, dict):
                body = dict(seeded)
        body.update(json.loads(_observed_lock(env)))
        write_file(path, json.dumps(body, indent=2, sort_keys=True) + "\n")
    for name, data in (spec.get("files_bytes") or {}).items():
        write_file(os.path.join(tree, name), bytes(data))
    return tree


def _run(argv, cwd, timeout, paths=None):
    env = dict(os.environ)
    for key, folder in (paths or {}).items():
        env["BVH_PATH_" + key.upper()] = os.path.join(cwd, *folder.split("/"))
    env[ACTIVE_ENV] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # A child that starts PowerShell (a hook, a launcher) keeps its module cache
    # under LOCALAPPDATA; with none it writes `Microsoft\Windows\PowerShell`
    # beside its working directory — which is this repository for an acceptance
    # test. One scratch folder per run, removed after it.
    scratch = tempfile.mkdtemp(prefix="bvh-appdata-")
    env["LOCALAPPDATA"] = scratch
    env["APPDATA"] = scratch
    try:
        run = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                             timeout=timeout, env=env,
                             encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return None, "", "", "timeout"
    except OSError as exc:
        return None, "", f"{type(exc).__name__}: {exc}", "oserror"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return run.returncode, run.stdout or "", run.stderr or "", None


def refusal_code(stdout, stderr):
    """The code of the JSON refusal on stdout; the last object printed wins."""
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
    match = CODE_IN_JSON.search(text)
    return match.group(1) if match else None


def _seed_problem(spec, exit_code, stdout, stderr, problem):
    """Why one seed run is not the expected refusal, or None."""
    if problem == "timeout":
        return ("seed_timeout", f"the seed did not finish in {SEED_TIMEOUT}s")
    if problem == "oserror":
        return ("seed_error", stderr.strip()[-300:])
    combined = stdout + stderr
    # A crash is not a refusal. A traceback on stderr always counts; one on
    # stdout counts unless a refusal report already came with its code (a nested
    # runner prints the inner traceback inside a JSON string).
    if TRACEBACK in (stderr or "") or (TRACEBACK in (stdout or "")
                                       and not spec.get("expect_code")):
        return ("seed_traceback", combined.strip()[-400:])
    if exit_code == 0:
        return ("seed_passed_on_violation",
                "the seeded violation passed, so the control is not live")
    want = spec.get("expect_code")
    if not want:
        return ("seed_code_missing", "the seed names no exact code")
    found = refusal_code(stdout, stderr)
    if found != want:
        return ("expected_code_mismatch",
                f"expected code {want!r}, found {found!r}")
    text = spec.get("expect_text")
    if text and text not in combined:
        return ("seed_text_missing", f"{text!r} not in the output")
    return None


def _twin_problem(exit_code, stdout, stderr, problem):
    if problem == "timeout":
        return ("twin_timeout", f"the twin did not finish in {SEED_TIMEOUT}s")
    if problem == "oserror":
        return ("clean_twin_failed", stderr.strip()[-300:])
    if TRACEBACK in (stdout + stderr):
        return ("clean_twin_failed", (stdout + stderr).strip()[-400:])
    if exit_code != 0:
        return ("clean_twin_failed",
                f"expected exit 0, got {exit_code}: "
                f"{(stdout + stderr).strip()[-300:]}")
    return None


def _at_problem(exit_code, stdout, stderr, problem, dotted):
    """An acceptance test that did not positively pass."""
    if problem == "timeout":
        return ("acceptance_test_failed", f"the test did not finish in {SEED_TIMEOUT}s")
    combined = stdout + stderr
    if "Ran 0 tests" in combined:
        return ("acceptance_test_zero_tests", "the test was not collected")
    method = dotted.rsplit(".", 1)[-1]
    # The verbose runner prints "<method> (<module>.<Class>.<method>) ... <verdict>".
    # Only the verdict after the ellipsis counts: a method *named* "skipped" is a
    # method, not a skipped test.
    verdicts = []
    for line in combined.splitlines():
        stripped = line.strip()
        if not stripped.startswith(method + " ("):
            continue
        _head, _sep, tail = stripped.partition("...")
        verdicts.append(tail.strip())
    if not verdicts:
        return ("acceptance_test_failed",
                f"no result line for {dotted}: {combined.strip()[-400:]}")
    joined = " ".join(verdicts)
    if "skipped" in joined:
        return ("acceptance_test_skipped", joined[:200])
    if "expected failure" in joined:
        return ("acceptance_test_expected_failure", joined[:200])
    if "unexpected success" in joined:
        return ("acceptance_test_unexpected_success", joined[:200])
    if exit_code != 0:
        return ("acceptance_test_failed", combined.strip()[-600:])
    if not all(verdict == "ok" for verdict in verdicts):
        return ("acceptance_test_failed",
                f"the test did not pass: {joined[:200]}")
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
    tree = build_tree(os.path.join(base, "seed"), seed, root)
    argv = substitute(command(entry, root, tree, seed.get("args") or ()), root, tree)
    exit_code, stdout, stderr, problem = _run(
        argv, tree, SEED_TIMEOUT, entry.seed.get("paths"))
    failure = _seed_problem(seed, exit_code, stdout, stderr, problem)
    if failure is not None:
        result.seed = result.reason = failure[0]
        result.detail = failure[1]
        return result
    result.seed = "ok"

    twin = entry.twin
    twin_tree = build_tree(os.path.join(base, "twin"), twin, root)
    twin_argv = substitute(command(entry, root, twin_tree, twin.get("args") or ()),
                           root, twin_tree)
    exit_code, stdout, stderr, problem = _run(
        twin_argv, twin_tree, SEED_TIMEOUT, entry.twin.get("paths"))
    failure = _twin_problem(exit_code, stdout, stderr, problem)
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
            [sys.executable, "-m", "unittest", "-v", dotted], tests_dir, SEED_TIMEOUT)
        failure = _at_problem(exit_code, stdout, stderr, problem, dotted)
        if failure is not None:
            result.at_test = result.reason = failure[0]
            result.detail = failure[1]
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
    root = os.path.abspath(root)
    if path is None:
        return os.path.join(root, *FREEZE_PATH.split("/"))
    return path if os.path.isabs(path) else os.path.join(root, path)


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
    unknown = sorted(set(only or ()) - {entry.id for entry in entries})
    if unknown:
        # zero controls run is never a pass
        raise SeedRefused("control_unknown", ", ".join(unknown))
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
        problems = list(getattr(exc, "problems", ()))
        code = problems[0]["code"] if problems else getattr(
            exc, "code", type(exc).__name__)
        document = {"ok": False, "code": code,
                    "detail": getattr(exc, "detail", str(exc))}
        if problems:
            document["problems"] = problems
        print(json.dumps(document, indent=2))
        return 1
    document = report.as_dict()
    print(json.dumps(document, indent=2))
    return 0 if document["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
