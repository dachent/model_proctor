#!/usr/bin/env python3
"""runner — thin task-owning dispatch runner (MVP-001, issue #27).

A minimal deterministic control plane: task intake with observable features,
frozen task-start lane selection, worker dispatch through the delegate wrapper
(transport only), leader-executed verification, tree-bound acceptance receipts,
stagnation detection, and an append-only task record.

Designs out the frozen cascade's trust-boundary defects at birth:
  #17  receipts bind a tree signature; any mutation after verify stales them
  #18  a config-surface manifest (conftest.py, pytest.ini, ...) is hashed at
       init; new verification-affecting files reject verification
  #19  verifier commands are argv arrays — no POSIX shlex on Windows paths
  #20  a workspace inside a parent git repo is refused unless it IS the root

Sealed trust boundary (TOOL-013/TOOL-014): worker CLIs run in an isolated,
seeded KIMI_CODE_HOME (delegate side); runner state, receipts, the task
ledger, and sealed verifier payloads live OUTSIDE the agent-writable
workspace (default <ws_parent>/.runner-state/<ws>-<hash>, override with
--state-dir); at verify time, verification inputs whose content diverges
from the sealed copy are restored and the receipt flags the tamper
(restore-and-flag, ATIF class) while added/removed surface files reject.

Dispatch scratch (#115): the run dir, the isolated home, and the prompt task
file live under ONE structured root — <root>/{runs,homes}/<dispatch-id> and
<root>/taskfiles/<uuid>.txt, default C:\Dev\scratch\model-proctor, override
MODEL_PROCTOR_SCRATCH — never the system %TEMP%. Each dispatch start sweeps
what no live dispatch can still be using (see sweep_orphan_homes).

Acceptance gate (TOOL-015/016/018). The gate consumes what verify records:
  - a receipt flagged tamper_detected is refused, not merely annotated;
  - a receipt is bound to the dispatch count it was written at, so
    verify -> dispatch -> accept can no longer accept the earlier green;
  - the verification contract (verifier argv, seal list) is pinned into
    external state at init, and verify refuses when the workspace task file
    diverges from the pin;
  - a workspace file shadowing a `-m` verifier module rejects verification
    (cmd_verify runs with cwd=ws, so the workspace is sys.path[0]);
  - the git tree signature hashes the content of every non-clean path, not
    just `git status` letters, which alone never staled an already-dirty
    file that was edited again.

Known residuals (#40). The state root is at a path the worker can compute
and write -- there is no OS-level confinement -- and the installed tool
directory is user-writable. `init --reinit` and the --state-dir boundary
check narrow the accidental cases; they do not make receipts unforgeable.
Treat the boundary as tamper-EVIDENT against a non-adversarial worker, not
sealed against a hostile one.

Stdlib only, Python 3.10, Windows-native.

Commands:
  lane     --task task.json                          print the frozen lane decision
  init     --workspace ws --task task.json           validate + seal + snapshot state
  dispatch --workspace ws --task task.json           run one worker attempt
  verify   --workspace ws --task task.json           leader-side acceptance check
  accept   --workspace ws --task task.json           refuse unless receipt fresh+green
  record   --workspace ws --task task.json [--wire wire.jsonl ...] [--pricing pricing.yaml]
                                                     (--wire is required when
                                                     --pricing asks to meter a
                                                     dispatched task; with no
                                                     --pricing the row is a
                                                     flat-rate record)
  status   --workspace ws                            print runner state
  timeouts --task task.json [--delegate path]        report the timeout stack;
                                                     refuse an inverted one
  (stateful commands accept --state-dir to relocate the external state root)

Every command prints exactly one JSON object on stdout. Exit 0 = success,
1 = refused/failed, 2 = usage error, 3 = missing/bad config, 4 = internal.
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
import threading
import time
import uuid
from pathlib import Path

SCHEMA_VERSION = 1
STATE_DIR = ".runner"

# Lane ids. The lane table is FROZEN for the MVP experiment (#26 Phase 3 gate:
# no per-run discretionary relabeling).
LANES = ("flash", "glm", "k3")

# lane -> agent name in delegate's agents.json (roster names per README history).
# 2026-08-28 roster rotation: kimi's synced fireworks roster dropped both
# deepseek-v4-flash-0731 and glm-5p2. Flash lane -> glm-5p3-flash (dispatch-
# verified 2026-08-28; the 0731 snapshot arm had beaten gpt-oss-120b on the v3
# corpus: 30/30 hidden vs 29/30, $0.0120 vs $0.0143 per hidden-pass, #23 — its
# measured numbers do not carry over). GLM lane -> glm-5p3 (user-directed
# successor): glm-5p3 404'd (not deployed) earlier on 2026-08-28 and went live
# later that day (direct probe dispatch OK); the glm-5p2 alias was re-added to
# kimi's config and serves, so it remains a rollback option.
# 2026-10-26 roster rotation (owner-directed): flash lane -> deepseek-v4p1-flash-1017
# (the dated 2026-10-17 snapshot; the undated deepseek-v4p1-flash is the 2026-09-10
# one) and k3 lane -> ember-1. Both are UNMEASURED arms: the flash lane's
# $0.0096/hidden-pass belongs to the retired glm-5p3-flash, and the k3 lane's
# marathon hypothesis to the retired kimi-k3; neither carries over.
# 2026-10-26 seat rename (owner-directed, same day, its own decision): the ids
# WERE renamed to role names — flash -> marathon-worker, glm ->
# substantial-worker, k3 -> expert-worker (was glm-flash-worker / glm-worker /
# k3-worker). A seat id now names the ROLE the owner buys, not the model sitting
# in it: the flash seat is the cheap one you can afford to run long, the glm seat
# is the engineering middle, the k3 seat is the most capable. Read the model in
# the README roster, never the id. This supersedes the earlier same-day comment
# that said the ids were deliberately not renamed. A rename is still an
# interface change: the installed agents.json must carry the same keys (runbook
# Phase 5), and a missed rename fails loudly — dispatch refuses an unknown seat.
# 2026-10-30 model swap (owner-directed, k3 lane only): the model in expert-worker
# became kimi-k3p1-pro (from ember-1). The seat id did not move — it is a role
# name — and the arm is still UNMEASURED. Its price row is 2/3 of kimi-k3's on
# every field, so it does not inherit kimi-k3's row (see evals/pricing.yaml).
DEFAULT_AGENT_MAP = {
    "flash": "marathon-worker",
    "glm": "substantial-worker",
    "k3": "expert-worker",
}

# Files that can change what verification means without touching scope (#18).
CONFIG_SURFACE_NAMES = frozenset({
    "conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml",
    "sitecustomize.py", ".coveragerc", "Makefile",
})
CONFIG_SURFACE_GLOBS = ("*.pth",)

# Lateral switch map for execution stagnation (#26 failure-class table, MVP
# subset: provider failures switch lane class, not intelligence).
LATERAL_SWITCH = {"flash": "glm", "glm": "k3", "k3": "glm"}

# TOOL-033 phase semantics: timeout_s owns the DISPATCH (payload-launch)
# phase only; verify_timeout_s owns the VERIFY phase. Neither spans a
# detached payload's lifetime — the monitor phase is clock-free by design.
DEFAULT_BUDGET = {"max_dispatches": 4, "max_stagnant": 3, "timeout_s": 1800,
                  "verify_timeout_s": 600}

# TOOL-036: the runner is read-only with respect to the worker tree. Past
# the derived wrapper breaker (timeout_stack.runner_breaker_s, #108 — the
# historical "+ 120" margin, now owned by the one sizing authority) it
# REQUESTS termination from the delegate (the sole kill authority) and
# reports the outcome; it never kills the delegate.
# Env overrides exist for hermetic tests.
TERMINATION_REQUEST_WAIT_S = 60


# ── small utilities ─────────────────────────────────────────────────────

def _emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, indent=2, sort_keys=True) + "\n")
    return code


def _write_json_atomic(path, data):
    """fsync + os.replace; cleans up the temp file on any failure."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_json(path, what):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(_emit({"error": f"{what} not found: {path}"}, 3))
    except json.JSONDecodeError as e:
        raise SystemExit(_emit({"error": f"{what} is not valid JSON: {e}"}, 3))


def _sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def _sha256_file(path):
    return _sha256_bytes(Path(path).read_bytes())


# ── measurement doctrine (#109 / TOOL-038) ──────────────────────────────
# Two path classes, two failure semantics:
#   MONITOR paths (cmd_status, the dispatch-loop progress drain, the accept
#     in-flight gate, the orphan sweep) read ONLY runner-state files and
#     payload-emitted heartbeat files on local disk. A failed or degraded
#     measurement = ABSTAIN: report measurement_degraded naming the
#     component, exit 0, and NEVER kill or refuse on a measurement that
#     could not be taken.
#   ACCEPTANCE paths (cmd_init baselining, cmd_verify receipts, cmd_accept
#     staleness checks) FAIL CLOSED: a measurement that cannot finish within
#     MEASUREMENT_BUDGET_S refuses the acceptance action. The refusal IS the
#     abstention — no certificate is issued over an unmeasured tree.
# _git_toplevel's None-abstain (:320-329) is not a violation of this: it
# selects the files: manifest branch of tree_signature, which is itself a
# full measurement. _porcelain_entries fails closed (:357-363) and serves
# acceptance paths only, which this doctrine makes explicit.

MEASUREMENT_BUDGET_S = 120.0


class MeasurementTimeout(Exception):
    """A workspace measurement exceeded its wall-clock budget (#109)."""

    def __init__(self, what):
        super().__init__(f"measurement timeout: {what}")
        self.what = what


def _measure_with_deadline(fn, budget_s, what):
    """Run fn() in a daemon thread under a wall-clock budget.

    Why a thread and not a pre-check: a wedged tree (OneDrive/SMB) blocks
    INSIDE a read syscall, which no deadline check between files can
    preempt. On expiry the caller gets MeasurementTimeout and the daemon
    thread is abandoned — runner commands are one-shot processes, so the
    abandoned thread dies with process exit (a documented residual, same
    honesty class as the Popen->assign window in delegate.py)."""
    box = {}

    def _run():
        try:
            box["result"] = fn()
        except BaseException as e:  # propagate, including SystemExit
            box["error"] = e

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(budget_s)
    if t.is_alive():
        raise MeasurementTimeout(what)
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _norm(p):
    return os.path.normcase(os.path.normpath(str(p)))


# ── task + lane ─────────────────────────────────────────────────────────

_TASK_SCHEMA = None


def _task_schema():
    """core/task_schema.py — the one task-schema policy (#83 TOOL-030 M0).

    Resolved for both layouts: the repo (harnesses/kimi-code/runner/ ->
    <repo>/core/) and the flat install (a sibling file install.py ships
    beside runner.py). Cached; a missing module is a broken install and
    refuses loudly rather than silently validating nothing.
    """
    global _TASK_SCHEMA
    if _TASK_SCHEMA is None:
        import importlib.util
        here = Path(__file__).resolve().parent
        # The candidates tuple must not be built eagerly: in the flat install
        # `here` is C:/Tools/model-proctor, which has no parents[2], and the
        # unguarded index crashed every installed command (caught by the
        # installed smoke 2026-09-09, fixed same day; see the flat-layout
        # regression test in test_task_schema_gate.py).
        candidates = [here / "task_schema.py"]
        if len(here.parents) > 2:
            candidates.append(here.parents[2] / "core" / "task_schema.py")
        for cand in candidates:
            if cand.is_file():
                spec = importlib.util.spec_from_file_location("task_schema", str(cand))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _TASK_SCHEMA = mod
                break
        else:
            raise SystemExit(_emit({"error": "task_schema_module_missing"}, 4))
    return _TASK_SCHEMA


_TIMEOUT_STACK = None


def _timeout_stack():
    """core/timeout_stack.py — the one timeout sizing authority (#108).

    Same dual-layout resolution as _task_schema: repo checkout
    (harnesses/kimi-code/runner/ -> <repo>/core/) and flat install (sibling
    file shipped by scripts/install.py). A missing module is a broken
    install and refuses loudly rather than silently skipping the invariant.
    """
    global _TIMEOUT_STACK
    if _TIMEOUT_STACK is None:
        import importlib.util
        here = Path(__file__).resolve().parent
        candidates = [here / "timeout_stack.py"]
        if len(here.parents) > 2:
            candidates.append(here.parents[2] / "core" / "timeout_stack.py")
        for cand in candidates:
            if cand.is_file():
                spec = importlib.util.spec_from_file_location("timeout_stack", str(cand))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _TIMEOUT_STACK = mod
                break
        else:
            raise SystemExit(_emit({"error": "timeout_stack_module_missing"}, 4))
    return _TIMEOUT_STACK


_HEARTBEAT_MOD = "unset"


def _heartbeat_module():
    """delegate/heartbeat.py — the payload progress protocol (#105/TOOL-034).

    Same two-layout resolution as _task_schema (repo: sibling
    harnesses/kimi-code/delegate/; flat install: a sibling file), but
    FAIL-SOFT per the #109 doctrine: an unresolvable or unimportable module
    means payload progress is unmeasurable — abstain (None), never refuse.
    """
    global _HEARTBEAT_MOD
    if _HEARTBEAT_MOD == "unset":
        import importlib.util
        here = Path(__file__).resolve().parent
        _HEARTBEAT_MOD = None
        for cand in (here / "heartbeat.py",
                     here.parent / "delegate" / "heartbeat.py"):
            if cand.is_file():
                spec = importlib.util.spec_from_file_location("heartbeat",
                                                              str(cand))
                mod = importlib.util.module_from_spec(spec)
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    break  # unimportable == unmeasurable: abstain
                _HEARTBEAT_MOD = mod
                break
    return _HEARTBEAT_MOD


def _heartbeat_file(root, dispatch_id):
    """Payload heartbeat side channel: <state>/heartbeats/<dispatch_id>.jsonl.

    Lives with the runner state (outside the workspace, local fs) so monitor
    reads never touch worker-writable or sync-deferred trees (#109)."""
    return Path(root) / "heartbeats" / f"{dispatch_id}.jsonl"


def load_task(path):
    task = _load_json(path, "task file")
    missing = [k for k in ("task_id", "prompt", "scope", "verifier") if k not in task]
    if missing:
        raise SystemExit(_emit({"error": f"task missing required fields: {missing}"}, 3))
    # M0 (#83): strict, shared type validation. Before this a string "false"
    # feature was truthy at the lane table and routed real work to the flash
    # lane (A12); unknown feature keys and non-numeric budgets passed the
    # same way. The presence checks below stay for their documented shapes.
    schema = _task_schema()
    try:
        schema.validate_task(task)
    except schema.TaskSchemaError as e:
        raise SystemExit(_emit({"error": "task_schema_invalid",
                                "field": e.field, "detail": e.detail}, 3))
    if task.get("lane") is not None and task["lane"] not in LANES:
        raise SystemExit(_emit({"error": "task.lane_not_a_lane",
                                "lane": task["lane"], "lanes": list(LANES)}, 3))
    if not isinstance(task["scope"], list) or not task["scope"]:
        raise SystemExit(_emit({"error": "task.scope must be a non-empty list"}, 3))
    argv = task["verifier"].get("argv")
    if not isinstance(argv, list) or not argv:
        # Deliberately no shell-string form: argv arrays only (#19).
        raise SystemExit(_emit({"error": "task.verifier.argv must be a non-empty array"}, 3))
    task.setdefault("features", {})
    task.setdefault("budget", dict(DEFAULT_BUDGET))
    for k, v in DEFAULT_BUDGET.items():
        task["budget"].setdefault(k, v)
    # #108 tripwire: margins are constants only this repo can edit, so an
    # inverted stack means a code change broke the derivation — refuse at
    # every command boundary, not in production.
    _stack = _timeout_stack()
    _violations = _stack.validate_stack(
        _stack.stack_layers(task["budget"]["timeout_s"],
                            _stack.KILL_GRACE_MAX_S))
    if _violations:
        raise SystemExit(_emit({"error": "timeout_stack_inverted",
                                "violations": _violations}, 3))
    return task


def lane_for(features):
    """Frozen task-start lane table (#26 Increment 2). Returns (lane, reasons)."""
    if features.get("open_ended") or features.get("marathon"):
        return "k3", ["open-ended/marathon task shape -> K3 task-owning worker"]
    if features.get("multi_module") or features.get("unfamiliar_repo"):
        return "glm", ["substantial multi-module/unfamiliar-repo work -> GLM worker"]
    if (features.get("bounded") and features.get("known_location")
            and features.get("objective_acceptance")):
        return "flash", ["localized + bounded + objective acceptance -> Flash worker"]
    return "glm", ["default: substantial work without a bounded signature -> GLM worker"]


# ── production-runner guard ─────────────────────────────────────────────
# Incident class (example-repo week-run 2026-08-25): a task driving a
# production pipeline orchestrator was feature-declared "bounded +
# known_location" and dispatched to the flash lane; worker #1 burned its whole
# budget discovering environment prerequisites (the PROJ-231 durable
# checkout) that live statically in the orchestrator's own preflight surface.
# Deterministic rule: tasks that drive production runners are never flash —
# regardless of declared features — and their leader must attach preflight
# receipts before any dispatch.

PRODUCTION_RUNNER_PATTERNS = (
    "run_week.ps1",
    "src.run_all",
    "src.run_weekly",
    "run_readiness_doctor",
    "morning_battery",
)


def production_guard(task):
    """Known-entrypoint denylist over leader-authored task text.

    Deterministic *given the text* — but the text is the same surface that
    mis-declared features in the originating incident, so a prompt that never
    names a known entrypoint ("run the weekly pipeline") evades this entirely.
    It hardens recurrences of a known incident; it is not a general ops-class
    detector. Returns (is_production, matched).
    """
    hay = "\n".join([
        str(task.get("prompt", "")),
        json.dumps(task.get("scope", [])),
        json.dumps(task.get("verifier", {})),
    ]).lower()
    matched = sorted({p for p in PRODUCTION_RUNNER_PATTERNS if p.lower() in hay})
    return bool(matched), matched


def check_production_guard(task, lane):
    """Refuse illegal production/lane combinations at init time.

    flash is forbidden for production-runner tasks unless the leader set an
    explicit ``lane`` in the task file (the skill's documented override path —
    an explicit override is a reviewed decision, not feature guesswork).
    Returns an advisory dict for state/output, or None for non-production.
    """
    is_prod, matched = production_guard(task)
    if not is_prod:
        return None
    if lane == "flash" and not task.get("lane"):
        raise SystemExit(_emit({
            "error": "flash_lane_forbidden_production_runner",
            "detail": (
                "task drives production pipeline runners; the flash lane is "
                "ineligible (multi-hour supervised ops work). Set an explicit "
                "`lane` override with justification in the task file, or let "
                "the features classify honestly."
            ),
            "matched_patterns": matched,
        }, 1))
    return {"production_task": True, "matched_patterns": matched}


# ── workspace surface / tree signatures ──────────────────────────────────

def _is_config_surface(relpath):
    name = os.path.basename(relpath)
    if name in CONFIG_SURFACE_NAMES:
        return True
    return any(Path(name).match(g) for g in CONFIG_SURFACE_GLOBS)


def _walk_files(ws):
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if d not in (STATE_DIR, ".git", "__pycache__")]
        for f in sorted(files):
            p = os.path.join(root, f)
            yield os.path.relpath(p, ws).replace(os.sep, "/"), p


def config_surface(ws):
    """{relpath: sha256} of every verification-affecting config file (#18)."""
    return {rel: _sha256_file(p) for rel, p in _walk_files(ws) if _is_config_surface(rel)}


def _git_toplevel(ws):
    try:
        r = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip()


def check_workspace_root(ws):
    """#20: refuse a nested workspace that would bind to a parent repo."""
    top = _git_toplevel(ws)
    if top is None:
        return  # not a git repo at all: fine, file-manifest signatures are used
    if _norm(top) != _norm(ws):
        raise SystemExit(_emit({
            "error": "workspace_is_not_repo_root",
            "detail": f"workspace {ws} resolves to enclosing repo {top}; "
                      f"refusing to bind runner state to a parent repository",
        }, 1))


def _porcelain_entries(ws):
    """[(xy, relpath)] parsed from -z porcelain v1. Fails closed.

    -z is required: with core.quotePath on (the default) the newline-delimited
    form C-quotes any path containing non-ASCII, quotes, or backslashes, and a
    naive parser corrupts those. Rename/copy records carry a second
    origin-path field that must be consumed, not read as another entry.
    """
    r = subprocess.run(
        ["git", "-C", str(ws), "status", "--porcelain=v1", "-z",
         "--untracked-files=all"],
        capture_output=True, timeout=60)
    if r.returncode != 0:
        raise SystemExit(_emit({
            "error": "git_status_failed",
            "detail": "cannot compute a tree signature; refusing rather than "
                      "signing empty output",
            "stderr": r.stderr.decode("utf-8", "replace")[-400:],
        }, 1))
    fields = r.stdout.decode("utf-8", "surrogateescape").split("\0")
    entries, i = [], 0
    while i < len(fields):
        f = fields[i]
        if not f or len(f) < 4:
            i += 1
            continue
        xy = f[:2]
        entries.append((xy, f[3:]))
        if "R" in xy or "C" in xy:
            i += 1          # consume the origin path of a rename/copy record
        i += 1
    return entries


def tree_signature(ws):
    """Signature of the exact tree a verifier ran against.

    Git workspace: HEAD + the non-clean entry set + the sha256 of each
    non-clean path + the config surface.
    Non-git workspace: hash of the sorted (relpath, sha256) manifest.
    Either way, ANY mutation after verify produces a different signature (#17).
    """
    if _git_toplevel(ws) is not None:
        head = subprocess.run(["git", "-C", str(ws), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=30)
        # An unborn branch (git init, no commit) legitimately has no HEAD;
        # mark it explicitly rather than signing empty output.
        head_part = head.stdout.strip() if head.returncode == 0 else "<unborn>"
        rows = []
        for xy, rel in _porcelain_entries(ws):
            rows.append(f"{xy} {rel}")
            # Porcelain reports status letters and paths, never content: a
            # file already reading ' M path' keeps a byte-identical line when
            # re-edited, so HEAD + status alone does NOT stale a receipt on
            # the very mutation class this signature exists to catch. Hash
            # the non-clean set — small after a dispatch, unlike the tree.
            fp = Path(ws) / rel
            if fp.is_file():
                try:
                    rows.append("  " + _sha256_file(fp))
                except OSError:
                    rows.append("  <unreadable>")
            elif fp.is_dir():
                rows.append("  <dir>")
            else:
                rows.append("  <absent>")
        # The config surface is walked directly rather than through git, so
        # verification-affecting files hidden by .gitignore are bound here.
        for rel, digest in sorted(config_surface(ws).items()):
            rows.append(f"cfg {digest}  {rel}")
        payload = (head_part + "\n" + "\n".join(rows)).encode("utf-8")
        return "git:" + _sha256_bytes(payload)
    rows = []
    for rel, p in _walk_files(ws):
        rows.append(f"{_sha256_file(p)}  {rel}")
    return "files:" + _sha256_bytes("\n".join(sorted(rows)).encode("utf-8"))


def _verifier_modules(argv):
    """Module names a `-m` verifier would import (`-m x` and `-mx` forms)."""
    mods = []
    for i, a in enumerate(argv):
        if a == "-m" and i + 1 < len(argv):
            mods.append(argv[i + 1])
        elif a.startswith("-m") and len(a) > 2 and not a.startswith("--"):
            mods.append(a[2:])
    return mods


def module_shadow_check(task, ws, probe_cwd):
    """Workspace files that would hijack a `-m MOD` verifier.

    `python -m MOD` puts the process cwd at sys.path[0], and cmd_verify runs
    the verifier with cwd=ws — so ws/MOD.py or ws/MOD/__init__.py resolves
    ahead of the real module. A one-line ws/unittest.py turns a failing suite
    into exit 0. Neither name is in CONFIG_SURFACE_NAMES, and a `-m` argument
    is not a workspace file, so seal_files() never covers it and the
    added/removed surface check never fires.

    Only a candidate that ALSO resolves outside the workspace counts: a module
    that exists only in the tree is the verifier's intended target, not a
    shadow. Returns a sorted list of shadowing relpaths.
    """
    shadowed = []
    for mod in _verifier_modules(task["verifier"]["argv"]):
        top = mod.split(".")[0]
        local = [c for c in (f"{top}.py", f"{top}/__init__.py")
                 if (Path(ws) / c).is_file()]
        if not local:
            continue
        probe = subprocess.run(
            [sys.executable, "-c",
             "import importlib.util as u, sys;"
             "sys.exit(0 if u.find_spec(sys.argv[1]) else 1)", top],
            capture_output=True, cwd=str(probe_cwd), timeout=60)
        if probe.returncode == 0:
            shadowed.extend(local)
    return sorted(set(shadowed))


# ── state (TOOL-014: OUTSIDE the agent-writable workspace) ──────────────

def _state_root(ws, state_dir=None):
    """Runner state root. Receipts, state, the ledger, and sealed verifier
    payloads must not be rewritable by the worker they judge — the default is
    a sibling of the workspace, not a directory inside it."""
    if state_dir:
        root = Path(state_dir).expanduser().resolve()
        wsr = Path(ws).resolve()
        if root == wsr or wsr in root.parents:
            raise SystemExit(_emit({
                "error": "state_dir_inside_workspace",
                "detail": "runner state must not be writable by the worker it "
                          "judges; choose a path outside the workspace. Note "
                          "that STATE_DIR is pruned by _walk_files, so an "
                          "in-workspace state root would also be invisible to "
                          "config_surface() and the files: tree signature.",
                "state_dir": str(root),
                "workspace": str(wsr),
            }, 1))
        return root
    ws_res = Path(ws).resolve()
    key = re.sub(r"[^A-Za-z0-9_.-]+", "_", ws_res.name)
    digest = hashlib.sha256(str(ws_res).encode("utf-8")).hexdigest()[:8]
    return ws_res.parent / ".runner-state" / f"{key}-{digest}"


def _state_path(root):
    return Path(root) / "state.json"


def _receipt_path(root, task_id):
    return Path(root) / f"receipt-{task_id}.json"


JOURNAL_WAIT_S = 2.0
IMPORT_SUFFIX = ".imported"


class JournalUnreadable(Exception):
    """The store's journal cannot be read: the state, and what it said."""

    def __init__(self, state, view):
        self.state = state
        self.view = view
        super().__init__("journal_%s: %r" % (state, view))
_LOOP_STATE = "unset"
_JOURNAL_CLIENTS = {}


def _journal_path(root):
    return Path(root) / "journal.jsonl"


def _loop_state():
    """core/loop_state.py, or None when it cannot be loaded (files mode only).

    Same two-layout resolution as _task_schema (repo: <repo>/core/; flat
    install: a sibling file, or `<tool>/loop/`). It is only ever needed when
    `MODEL_PROCTOR_CONTROL_DB` names a store: a runner in files mode never
    imports it, so the flat install keeps working with the loop folder alone.
    """
    global _LOOP_STATE
    if _LOOP_STATE == "unset":
        import importlib.util
        here = Path(__file__).resolve().parent
        _LOOP_STATE = None
        candidates = [here / "loop_state.py", here / "loop" / "loop_state.py"]
        if len(here.parents) > 2:
            candidates.append(here.parents[2] / "core" / "loop_state.py")
        for cand in candidates:
            if cand.is_file():
                spec = importlib.util.spec_from_file_location("loop_state",
                                                              str(cand))
                mod = importlib.util.module_from_spec(spec)
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    continue
                _LOOP_STATE = mod
                break
    return _LOOP_STATE


def _journal_store(root):
    """The one store the journal lives in, or None: the files, as always.

    The mode is named, never discovered: `MODEL_PROCTOR_CONTROL_DB` is the
    operator's explicit crossing (plan 3.4: the runner's state dir is not a loop
    root, so a `control.db` beside it would be some other tool's store). A named
    store that is missing or cannot be read refuses — it never reads as "no
    store", and it never falls back to the file.
    """
    named = os.environ.get("MODEL_PROCTOR_CONTROL_DB")
    if not named:
        # a journal that was moved to a store must not quietly journal to the
        # file again (review C.13): the store has to be named
        moved = sorted(Path(root).glob("journal.jsonl" + IMPORT_SUFFIX + "*"))
        if moved:
            raise SystemExit(_emit({
                "error": "journal_imported_without_store",
                "detail": f"{moved[0]} is here, so this journal was imported; "
                          f"name the store in MODEL_PROCTOR_CONTROL_DB instead "
                          f"of writing to the file again",
                "imported": str(moved[0])}, 1))
        return None
    module = _loop_state()
    if module is None:
        raise SystemExit(_emit({
            "error": "loop_state_module_missing",
            "detail": "MODEL_PROCTOR_CONTROL_DB names a store but "
                      "core/loop_state.py cannot be loaded"}, 4))
    try:
        store = module.store_for(Path(named).expanduser().parent,
                                 control_db=named)
    except Exception as exc:
        raise SystemExit(_emit({
            "error": "journal_store_unreadable",
            "detail": f"{type(exc).__name__}: {exc}"}, 1))
    return store


def _journal_client(store):
    key = str(store.db)
    client = _JOURNAL_CLIENTS.get(key)
    if client is None:
        client = _loop_state().LoopClient(store)
        _JOURNAL_CLIENTS[key] = client
    return client


def _journal_view(root):
    """(state, view) for this state dir's journal: read, stale, absent, unknown.

    The store is the record in control.db mode; a stale or unreadable snapshot
    is `unreadable`, never "no open dispatch" — an open set nobody can read is
    not an empty one.
    """
    store = _journal_store(root)
    if store is None:
        return "files", None
    client = _journal_client(store)
    snapshot = client.snapshot()
    # the one gate: the same question the host hook asks, and the same words
    try:
        allowed, reason = _loop_state().gate(store=store.db)
    except Exception as exc:                     # a gate nobody can read
        return "unreadable", {"reason": "%s: %s" % (type(exc).__name__, exc)}
    if not allowed:
        state = "stale" if str(reason).startswith("snapshot_stale") else             "unreadable"
        return state, {"reason": reason, "tick": snapshot.tick}
    journal_id = str(Path(root).resolve())
    journal = client.journals()
    view = journal.get(journal_id)
    if view is None:
        return "absent", {"journal_id": journal_id}
    return "ok", view


def _journal_append(root, rec, *, strict=False):
    """Append one JSON line to the append-only dispatch journal (#73/A1).

    Files mode is unchanged: the line is written, flushed and fsync'd, so a
    hard-killed runner leaves its `dispatch_open` behind as the evidence the
    dispatch happened.

    Control.db mode submits the line as a `journal.append` request and the
    governor's tick applies it in one unit with its ledger event. `strict` is
    for the line that must precede an action (`dispatch_open`): it waits for the
    answer and refuses the dispatch if the store did not take it, so
    "journalled before spawning" holds. Every other line is fire-and-forget: a
    journal write never masks or blocks what it annotates, exactly as before.
    """
    store = _journal_store(root)
    if store is None:
        p = Path(root) / "journal.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        seq = 0
        if p.is_file():
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    if ln.strip():
                        seq += 1
        rec = {"journal_seq": seq,
               "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
            # A1: the open record must survive a hard kill of the runner
            # itself — buffered writes die with the process; fsync is what
            # makes the open-before-spawn ordering actually durable.
            f.flush()
            os.fsync(f.fileno())
        return rec
    journal_id = str(Path(root).resolve())
    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}
    try:
        result = _journal_client(store).submit(
            "journal_append",
            {"source": "runner", "journal_id": journal_id, "record": record,
             "actor_role": "governor"},
            timeout=JOURNAL_WAIT_S if strict else 0.0)
    except Exception as exc:
        if strict:
            _close_unopened(root, rec, store, f"{type(exc).__name__}: {exc}")
            _refuse(root, "dispatch", {
                "error": "journal_not_applied",
                "journal_state": "unreadable",
                "detail": f"{type(exc).__name__}: {exc}",
                "requires": "the store takes the open line before a spawn"})
        return {"journal_seq": None, "journal_state": "refused",
                "detail": f"{type(exc).__name__}: {exc}", **record}
    state = result.get("state")
    if strict and state != "applied":
        _close_unopened(root, rec, store,
                        result.get("detail") or result.get("code"))
        _refuse(root, "dispatch", {
            "error": "journal_not_applied",
            "journal_state": state,
            "code": result.get("code"),
            "request": result.get("request"),
            "detail": result.get("detail") or result.get("code"),
            "requires": "a governor tick applies the open line before a spawn"})
    out = {"journal_seq": (result.get("payload") or {}).get("seq"),
           "journal_state": state, "at": record.get("at"), **rec}
    if result.get("request"):
        out["journal_request"] = result["request"]
    return out


def _refuse(sroot, action, obj, code=1):
    """Journal every verify/accept/dispatch refusal. Refusal rates are today
    unmeasurable (denominator zero) because refusals are stdout-only. Fail-open:
    a journal write failure must never mask the refusal."""
    try:
        _journal_append(sroot, {"event": "decision", "action": action,
                                "reason": (obj.get("reason") or obj.get("error")
                                           or obj.get("rejected")),
                                "exit": code})
    except OSError:
        pass
    raise SystemExit(_emit(obj, code))


def _close_unopened(root, record, store, why):
    """Close an open line that was never applied, in the queue it went to.

    The open line may be applied later (the request stays in the spool), so the
    same dispatch id gets a closing line behind it — `status` has no column of
    its own for `not_started`, so the word travels in the row's payload
    (review B13/B14). Best-effort: a failed close never masks the refusal.
    """
    try:
        _journal_append(root, {"event": "dispatch_finished",
                               "dispatch_id": record.get("dispatch_id"),
                               "task_id": record.get("task_id"),
                               "status": "not_started",
                               "detail": str(why)[:200]})
    except Exception:
        pass


def _journal_entries(root):
    state, view = _journal_view(root)
    if state in ("stale", "unreadable"):
        raise JournalUnreadable(state, view)
    if state in ("ok", "absent"):
        return list((view or {}).get("tail") or [])
    out = []
    p = Path(root) / "journal.jsonl"
    if not p.is_file():
        # A1 (issue #73): missing journal is the pre-C1 schema — always an
        # empty journal, never an error.
        return out
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                # A torn final line is the EXPECTED state after the crash
                # class this journal instruments (killed mid-write). Keep it
                # visible rather than discarding or failing on it.
                out.append({"event": "journal_line_unparseable", "raw": line[-200:]})
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _journal_tail_corrupt(root):
    """True when the journal's LAST line does not parse — the expected
    post-crash shape, reported instead of failing the reader."""
    state, view = _journal_view(root)
    if state in ("ok", "absent"):
        return bool((view or {}).get("tail_corrupt"))
    if state in ("stale", "unreadable"):
        return False
    p = Path(root) / "journal.jsonl"
    if not p.is_file():
        return False
    try:
        last = p.read_text(encoding="utf-8", errors="replace").rstrip("\n").rsplit("\n", 1)[-1]
    except OSError:
        return False
    if not last.strip():
        return False
    try:
        json.loads(last)
    except json.JSONDecodeError:
        return True
    return False


def _journal_open(root):
    """dispatch_id -> open entries still lacking a matching finish (or ack)."""
    state, view = _journal_view(root)
    if state in ("ok", "absent"):
        opened = (view or {}).get("open") or []
        return {row.get("dispatch_id"): row for row in opened}
    if state in ("stale", "unreadable"):
        raise JournalUnreadable(state, view)
    last = {}
    for e in _journal_entries(root):
        if e.get("event") == "dispatch_ack":
            last.pop(e.get("dispatch_id"), None)
            continue
        did = e.get("dispatch_id")
        if did is not None:
            last[did] = e
    return {did: e for did, e in last.items()
            if e.get("event") == "dispatch_open"}


def _ts_to_epoch(ts):
    """Parse the runner's local ISO timestamps back to epoch seconds."""
    try:
        return time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return None


def _payload_progress(sroot, open_ids):
    """#105/#109: payload-emitted progress for open dispatches.

    Monitor-path rule (#109): read ONLY runner-state and payload-emitted
    files; every failure downgrades to a status string; this function never
    raises and its output never feeds a kill or refusal. "stale"/"absent" are
    payload signals; "corrupt"/"unreadable"/"unavailable" and unjudgeable
    epochs are degraded MEASUREMENT (the bool)."""
    hb = _heartbeat_module()
    if hb is None:
        return {did: {"status": "unavailable"} for did in sorted(open_ids)}, \
            bool(open_ids)
    out, degraded = {}, False
    for did in sorted(open_ids):
        try:
            rec, status = hb.read_latest(str(_heartbeat_file(sroot, did)))
        except Exception:
            rec, status = None, "unreadable"
        entry = {"status": status}
        if rec is not None:
            entry.update({
                "stage": rec.get("stage"),
                "sub_stage": rec.get("sub_stage"),
                "counters": rec.get("counters") or {},
                "pid": rec.get("pid"),
            })
            epoch = rec.get("epoch")
            if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
                entry["age_seconds"] = round(time.time() - epoch)
                if hb.is_stale(rec):
                    entry["status"] = "stale"
            else:
                degraded = True  # freshness unjudgeable = degraded measurement
        if status in ("unreadable", "corrupt"):
            degraded = True
        out[did] = entry
    return out, degraded


def _load_state(root):
    p = _state_path(root)
    if not p.is_file():
        raise SystemExit(_emit({"error": "runner not initialized; run `init` first"}, 3))
    return _load_json(p, "runner state")


def check_state_identity(state, task, ws, sroot):
    """M1 (#83, A03/A04): external state is bound to ONE task in ONE workspace.

    dispatch/verify/accept/record all consume state selected by
    --workspace/--state-dir, and state has recorded task_id and workspace
    since the MVP — but nothing compared them. A different task file with the
    same verifier text, or a --state-dir reused from another workspace with a
    byte-identical tree, was consumed silently: task A's pinned contract,
    sealed copies and budget judging task B. `init --reinit` is the legal,
    counted identity change; every other boundary refuses the mismatch.
    """
    if state.get("task_id") != task["task_id"]:
        raise SystemExit(_emit({
            "error": "state_task_mismatch",
            "state_task_id": state.get("task_id"),
            "task_id": task["task_id"],
            "state_dir": str(sroot),
            "hint": "this state was initialized for a different task; "
                    "init --reinit is the deliberate identity change",
        }, 1))
    if state.get("workspace") != ws:
        raise SystemExit(_emit({
            "error": "state_workspace_mismatch",
            "state_workspace": state.get("workspace"),
            "workspace": ws,
            "state_dir": str(sroot),
            "hint": "this state was initialized for a different workspace; a "
                    "--state-dir reused across trees judges the wrong tree",
        }, 1))


def seal_files(task, ws, sroot):
    """Copy the verification payload out of the agent-writable workspace at
    init: task["seal"] entries + verifier argv file args + every config-surface
    file. Returns {relpath: sha256} of what was sealed."""
    files = set(task.get("seal", []))
    for a in task["verifier"]["argv"]:
        if a.startswith("{") or Path(a).is_absolute():
            continue
        if (Path(ws) / a).is_file():
            files.add(a.replace(os.sep, "/"))
    files |= set(config_surface(ws).keys())
    sealed = {}
    for rel in sorted(files):
        src = Path(ws) / rel
        if not src.is_file():
            continue
        dst = Path(sroot) / "sealed" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        sealed[rel] = _sha256_file(src)
    return sealed


# ── failure fingerprints / stagnation ───────────────────────────────────

def normalize_failure(text):
    """Normalize verifier output into a stable failure fingerprint input."""
    tail = (text or "")[-400:]
    tail = tail.lower()
    tail = re.sub(r"[0-9]+(\.[0-9]+)?s\b", " ", tail)          # timings
    tail = re.sub(r"[\w./\\-]+[\\/]", " ", tail)               # paths
    tail = re.sub(r"\d+", "#", tail)                            # numbers
    tail = re.sub(r"\s+", " ", tail).strip()
    return _sha256_bytes(tail.encode("utf-8"))[:16]


def classify_and_recommend(state, lane):
    """#26 failure-class table, MVP subset. Returns (class, recommendation)."""
    failures = state.get("failures", [])
    if not failures:
        return None, None
    last = failures[-1]
    if last.get("kind") == "provider_or_tool":
        return "provider_or_tool", {
            "action": "switch_provider_or_harness",
            "note": "provider/tool failure is not an intelligence escalation",
        }
    stagnant = state.get("budget", DEFAULT_BUDGET)["max_stagnant"]
    recent = [f["fingerprint"] for f in failures[-stagnant:]]
    if len(recent) == stagnant and len(set(recent)) == 1:
        return "execution_stagnation", {
            "action": "lateral_switch",
            "to_lane": LATERAL_SWITCH[lane],
            "note": "restart from a compact evidence packet, not the failed rationale",
        }
    return "execution_failure", {"action": "retry_same", "lane": lane}


# ── delegate transport ──────────────────────────────────────────────────

def resolve_delegate(explicit):
    for cand in (explicit, os.environ.get("DELEGATE_PATH"),
                 Path(_paths().get("tools")) / "delegate.py"):
        if cand and Path(cand).is_file():
            return str(cand)
    raise SystemExit(_emit({
        "error": "delegate.py not found; pass --delegate or set DELEGATE_PATH"}, 3))


def _request_termination(proc, request_file, wait_s):
    """Read-only terminal action (TOOL-036): request, bounded wait, never kill.

    Returns (outcome, stdout, stderr). outcome is one of:
      delegate_executed     the delegate ran its kill authority and exited
      unresolved            request delivered; delegate still wedged after wait
      request_write_failed  the request channel itself failed (wedged fs)
      no_request_channel    no request_file was configured for this dispatch
    """
    if not request_file:
        return "no_request_channel", "", ""
    try:
        with open(request_file, "w", encoding="utf-8") as f:
            json.dump({"reason": "delegate_wrapper_timeout",
                       "requested_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, f)
    except OSError:
        return "request_write_failed", "", ""
    try:
        out, err = proc.communicate(timeout=wait_s)
    except subprocess.TimeoutExpired:
        return "unresolved", "", ""
    return "delegate_executed", out, err


def run_delegate(delegate_py, agent, ws, prompt, timeout_s, on_heartbeat=None,
                 resume_from=None, child_home=None,
                 dispatch_id=None, heartbeat_file=None,
                 request_file=None, on_termination=None):
    """One worker attempt through the delegate wrapper. Returns the envelope.

    A5 (#73): instead of one blocking subprocess.run, poll the child so a
    `dispatch_heartbeat` journal record lands at least once per interval —
    `status` can then tell alive-but-slow from dead within one heartbeat
    instead of one full timeout. Kill semantics (TOOL-035):
    timeout_s + the derived runner breaker margin (timeout_stack
    .runner_breaker_s, #108: worst-case delegate ceiling + report margin)
    is a documented last-resort BACKSTOP, never
    the primary stall detector — the delegate's condition-based predicate
    (stall_guard, when enabled) owns the kill decision and attaches
    kill_evidence to the envelope. TOOL-036 (#107): past the backstop the
    runner REQUESTS termination via request_file and waits up to
    TERMINATION_REQUEST_WAIT_S for the delegate's kill authority to execute
    and emit its own attributed envelope; if the delegate stays wedged the
    runner reports delegate_wrapper_timeout with kill_authority
    unresolved_reported. The runner never kills the delegate.
    #105: dispatch_id/heartbeat_file wire the payload progress side channel;
    both are forwarded verbatim and the heartbeat file is drained by the
    caller's on_heartbeat.

    Opt-in resume-handoff (owner directive 2026-09-30): when resume_from
    carries a prior dispatch's child_session_id, the delegate is invoked
    with --resume-from so the worker continues its own session — context
    survives the dispatch caps. When child_home is set, the delegate reuses
    that isolated home so the session store persists across dispatches.
    Nothing changes when either is None."""
    # #108: the margin defaults to the sizing authority's derived breaker
    # margin; MP_WRAPPER_GRACE_S shrinks it only for hermetic tests.
    wrapper_grace = float(os.environ.get(
        "MP_WRAPPER_GRACE_S", _timeout_stack().RUNNER_BREAKER_MARGIN_S))
    request_wait = float(os.environ.get("MP_TERMINATION_REQUEST_WAIT_S",
                                        TERMINATION_REQUEST_WAIT_S))
    # #115: the prompt file goes under the structured scratch root, uuid-named,
    # so a hard-killed runner leaves an identifiable leftover under the one
    # swept root instead of a tmp*.txt in the system %TEMP%. The finally block
    # below removes it on every path this process survives; the sweep is what
    # catches the paths it does not.
    task_files_dir = scratch_root() / TASKFILES_DIRNAME
    try:
        task_files_dir.mkdir(parents=True, exist_ok=True)
        task_file = str(task_files_dir / f"{uuid.uuid4().hex}.txt")
        with open(task_file, "w", encoding="utf-8") as tf:
            tf.write(prompt)
    except OSError as e:
        raise SystemExit(_emit({
            "error": "scratch_root_unwritable",
            "detail": f"cannot write the prompt task file under the scratch "
                      f"root: {e}",
            "scratch_root": str(scratch_root()),
            "hint": f"set {SCRATCH_ROOT_ENV} to a writable directory",
        }, 4))
    deadline = time.monotonic() + timeout_s + wrapper_grace
    try:
        cmd = [sys.executable, delegate_py, "--agent", agent, "--workspace", str(ws),
               "--task-file", task_file, "--timeout", str(timeout_s)]
        if resume_from:
            cmd += ["--resume-from", resume_from]
        if child_home:
            cmd += ["--child-home", child_home]
        # #105: forwarded verbatim; the delegate injects them into the child
        # env. Whatever --delegate names must tolerate these two flags.
        if heartbeat_file is not None:
            cmd += ["--heartbeat-file", str(heartbeat_file)]
        if dispatch_id is not None:
            cmd += ["--dispatch-id", dispatch_id]
        if request_file:
            # Stale-file defense (TOOL-036): the delegate consumes the file on
            # its first poll; it must not exist before spawn.
            try:
                os.unlink(request_file)
            except OSError:
                pass
            cmd += ["--terminate-request-file", request_file]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
    except OSError:
        try:
            os.unlink(task_file)
        except OSError:
            pass
        raise

    def _on_deadline():
        outcome, o, e = _request_termination(proc, request_file, request_wait)
        if on_termination is not None:
            try:
                on_termination(outcome)
            except OSError:
                pass
        return outcome, o, e

    out, err = "", ""
    try:
        while True:
            remaining = deadline - time.monotonic()
            expired = remaining <= 0
            if not expired:
                try:
                    out, err = proc.communicate(timeout=min(remaining, 10))
                    break
                except subprocess.TimeoutExpired:
                    # A5 (#73): alive-but-slow vs dead must be distinguishable
                    # within one heartbeat interval, not one full timeout.
                    if on_heartbeat is not None:
                        try:
                            on_heartbeat()
                        except OSError:
                            pass
                    expired = time.monotonic() > deadline
            if expired:
                outcome, out, err = _on_deadline()
                if outcome != "delegate_executed":
                    return {"status": "timeout",
                            "error": "delegate_wrapper_timeout",
                            "kill_authority": "unresolved_reported",
                            "termination_request": outcome,
                            "duration_seconds": timeout_s, "agent": agent}
                break  # the delegate emitted its own attributed envelope
    finally:
        try:
            os.unlink(task_file)
        except OSError:
            pass
    line = (out or "").strip().splitlines()
    if not line:
        return {"status": "internal_error", "error": "empty delegate output",
                "stderr": (err or "")[-500:], "agent": agent,
                "kill_authority": "none"}
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError:
        return {"status": "internal_error", "error": "unparseable delegate envelope",
                "stdout_tail": (out or "")[-500:], "agent": agent,
                "kill_authority": "none"}


_PATHS = None


def _paths():
    """core/paths.py — the one write-path source (STO-1).

    Same dual-layout resolution as _task_schema: repo checkout
    (harnesses/kimi-code/runner/ -> <repo>/core/) and flat install (a sibling
    file install.py ships beside runner.py). A missing module is a broken
    install and refuses loudly: every default path would otherwise fall back
    to a literal.
    """
    global _PATHS
    if _PATHS is None:
        import importlib.util
        here = Path(__file__).resolve().parent
        candidates = [here / "paths.py"]
        if len(here.parents) > 2:
            candidates.append(here.parents[2] / "core" / "paths.py")
        for cand in candidates:
            if cand.is_file():
                spec = importlib.util.spec_from_file_location("paths", str(cand))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _PATHS = mod
                break
        else:
            raise SystemExit(_emit({"error": "paths_module_missing"}, 4))
    return _PATHS


# ── scratch root and the orphan sweep (#115) ────────────────────────────

# The delegate writes every per-dispatch artifact under ONE structured root —
# <root>/runs/<dispatch-id>, <root>/homes/<dispatch-id> — instead of the
# system %TEMP% (delegate.py resolves the same env var; the wrapper cannot
# import this module, so both resolve it identically). A temp path carries no
# dispatch identity: runner dispatches left 110 delegate-* run dirs and 114
# delegate-kimi-home-* homes (~450 MB) behind on the operator's workstation,
# because only pilot.py ever swept temp, and only for a glob it happened to
# know. Here the id is in the name, so one dispatch's state can be found,
# referenced, and removed as a unit.
SCRATCH_ROOT_ENV = "MODEL_PROCTOR_SCRATCH"
RUNS_DIRNAME = "runs"
HOMES_DIRNAME = "homes"
TASKFILES_DIRNAME = "taskfiles"

# Age past which a scratch artifact is a crash leftover, not live state. Long
# by design: a home is a metering source (the wire logs the leader records
# cost from) and, on the resume path, the session store a later dispatch
# continues — so nothing goes on a short guess.
DEFAULT_SCRATCH_MAX_AGE_S = 14 * 24 * 3600


def scratch_root():
    """The structured scratch root shared with the delegate (#115).

    STO-1: the root is resolved through `paths.resolve_scratch()`, which
    refuses a root outside the dispatch scratch class — a governor or global
    root, or a cloud-synced folder (plan 3.4: no bulk artifact in OneDrive).
    The refusal is loud: a misconfigured root stops the dispatch before
    anything is written, rather than filling a synced folder.
    """
    explicit = os.environ.get(SCRATCH_ROOT_ENV)
    root = Path(explicit) if explicit else Path(_paths().get("scratch"))
    return Path(_paths().resolve_scratch(root))


def sweep_orphan_homes(max_age_s=DEFAULT_SCRATCH_MAX_AGE_S, keep=(),
                       finished=(), root=None):
    """Remove scratch artifacts no live dispatch can still be using (#115).

    Best-effort by construction: every failure is reported in "errors" and the
    sweep keeps going, because a dispatch must never be blocked by
    housekeeping.

    What is NEVER removed:
      - any path in ``keep`` — the current dispatch's home, plus every home
        the current task's dispatches reference (the leader's metering
        sources, and the resume-handoff's session store for the task);
      - anything younger than ``max_age_s``, unless its dispatch id is in
        ``finished`` (a dispatch THIS state dir already recorded as finished
        for a different task: nothing can still be continuing it).

    ``runs/<dispatch-id>`` holds the captured child logs, so it is swept on
    age alone — the 14-day window is the archival grace the delegate's README
    asks the caller to give that evidence.

    Returns {"root", "removed", "kept", "errors"}: names, not paths, so the
    caller can print the result without leaking the operator's layout twice.
    """
    root = Path(root) if root is not None else scratch_root()
    keep_paths = {os.path.normcase(os.path.abspath(str(p))) for p in keep if p}
    finished_ids = {str(d) for d in finished if d}
    removed, kept, errors = [], [], []
    for kind in (HOMES_DIRNAME, TASKFILES_DIRNAME, RUNS_DIRNAME):
        base = root / kind
        try:
            entries = sorted(base.iterdir())
        except FileNotFoundError:
            continue  # nothing has been dispatched under this root yet
        except OSError as e:
            errors.append(f"{base}: {e}")
            continue
        for entry in entries:
            try:
                if os.path.normcase(os.path.abspath(str(entry))) in keep_paths:
                    kept.append(entry.name)
                    continue
                old = time.time() - entry.stat().st_mtime > max_age_s
                if not old and not (kind == HOMES_DIRNAME
                                    and entry.name in finished_ids):
                    kept.append(entry.name)
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
                removed.append(entry.name)
            except FileNotFoundError:
                continue  # a concurrent sweep got there first: it is gone
            except OSError as e:
                errors.append(f"{entry.name}: {e}")
    return {"root": str(root), "removed": removed, "kept": kept,
            "errors": errors}


def _sweep_scratch(sroot, state, dispatch_id):
    """#115: the dispatch-start housekeeping call. Never fatal."""
    keep = [str(scratch_root() / HOMES_DIRNAME / dispatch_id)]
    for d in state.get("dispatches", []):
        if d.get("child_home"):
            keep.append(d["child_home"])
    finished = set()
    try:
        entries = _journal_entries(sroot)
    except JournalUnreadable as exc:
        # an open set nobody can read is not an empty one: sweep nothing
        return {"root": str(scratch_root()), "removed": [], "kept": [],
                "errors": ["swept_nothing: journal_%s" % exc.state]}
    for e in entries:
        if (e.get("event") == "dispatch_finished" and e.get("dispatch_id")
                and e.get("task_id") != state.get("task_id")):
            finished.add(e["dispatch_id"])
    try:
        return sweep_orphan_homes(keep=keep, finished=finished)
    except Exception as e:  # noqa: BLE001 - housekeeping never blocks a dispatch
        return {"root": str(scratch_root()), "removed": [], "kept": [],
                "errors": [f"sweep_failed: {type(e).__name__}: {e}"]}


# STO-4 (08 must-fix 3): the verifier used to inherit `os.environ` minus two
# names, so every credential-shaped variable the leader held reached the
# verifier child. It is built from an allowlist now: what a verifier needs to
# run (the interpreter's own paths, a shell, temp, the profile) and nothing
# else. New variables are added here deliberately.
VERIFIER_ENV_ALLOW = (
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PATH",
    "TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "OS", "COMPUTERNAME", "USERNAME", "USERDOMAIN", "LANG", "LC_ALL",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONHASHSEED",
)


def verifier_environment(base=None):
    """The verifier's environment: an allowlist, plus bytecode off (A05/STO-4)."""
    base = os.environ if base is None else base
    allowed = set(VERIFIER_ENV_ALLOW)
    env = {key: value for key, value in base.items() if key.upper() in allowed}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


# ── commands ────────────────────────────────────────────────────────────

def cmd_lane(args):
    task = load_task(args.task)
    lane, reasons = lane_for(task["features"])
    out = {"task_id": task["task_id"], "lane": lane, "reasons": reasons}
    is_prod, matched = production_guard(task)
    if is_prod:
        out["production_task"] = True
        out["matched_patterns"] = matched
        if lane == "flash" and not task.get("lane"):
            out["guard"] = "flash_lane_forbidden_production_runner (init/dispatch will refuse)"
    return _emit(out)


def cmd_init(args):
    ws = str(Path(args.workspace).resolve())
    task = load_task(args.task)
    check_workspace_root(ws)
    sroot = _state_root(ws, args.state_dir)
    # Re-running init unconditionally re-sealed whatever was on disk NOW,
    # re-snapshotted the config surface, and reset dispatches/failures/accepted
    # -- so a worker never needed to forge a receipt, only to run `init`.
    # Re-initialisation is sometimes legitimate, so require the intent to be
    # stated and count it on state, where the leader can see it.
    prior = _state_path(sroot)
    reinit_count = 0
    if prior.is_file():
        if not getattr(args, "reinit", False):
            raise SystemExit(_emit({
                "error": "already_initialized",
                "detail": "state already exists for this workspace; re-running "
                          "init would re-seal the CURRENT tree as the baseline "
                          "and reset the dispatch budget. Pass --reinit if that "
                          "is what you intend.",
                "state_dir": str(sroot),
            }, 1))
        try:
            reinit_count = int(_load_json(prior, "runner state")
                               .get("reinit_count", 0)) + 1
        except (ValueError, TypeError):
            reinit_count = 1
    lane = task.get("lane") or lane_for(task["features"])[0]
    if lane not in LANES:
        raise SystemExit(_emit({"error": f"unknown lane: {lane}"}, 3))
    guard = check_production_guard(task, lane)
    sealed = seal_files(task, ws, sroot)
    try:
        init_surface = _measure_with_deadline(
            lambda: config_surface(ws), MEASUREMENT_BUDGET_S, "config_surface")
        init_sig = _measure_with_deadline(
            lambda: tree_signature(ws), MEASUREMENT_BUDGET_S, "tree_signature")
    except MeasurementTimeout as e:
        raise SystemExit(_emit({
            "error": "measurement_timeout",
            "detail": f"{e.what} exceeded the measurement budget "
                      f"({MEASUREMENT_BUDGET_S}s); refusing to baseline an "
                      f"unmeasured tree (#109: acceptance paths fail closed)",
        }, 1))
    state = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task["task_id"],
        "workspace": ws,
        "lane": lane,
        # A reviewed decision, recorded outside the worker-writable tree so
        # dispatch can honour it without re-reading the task file.
        "lane_override": bool(task.get("lane")),
        "reinit_count": reinit_count,
        # The verification contract, pinned OUTSIDE the agent-writable tree.
        # task.json is re-read on every command and lives in the workspace, so
        # an unpinned argv lets a worker swap the exam for print('ok').
        "verifier": task["verifier"],
        "task_seal": sorted(task.get("seal", [])),
        "scope": task["scope"],
        "budget": task["budget"],
        "init_config_surface": init_surface,
        "init_tree_sig": init_sig,
        "sealed": sealed,
        "dispatches": [],
        "failures": [],
        "accepted": False,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _write_json_atomic(_state_path(sroot), state)
    # A2 (#73): a reinit rewrite must not silently re-date the activity trail.
    # It is a real leader action, so it is journaled (preserving the trail)
    # while the STALL clock keeps reading dispatch-lifecycle records only.
    _journal_append(sroot, {
        "event": "task_init", "task_id": task["task_id"],
        "reinit": bool(reinit_count), "lane": lane,
        "reinit_count": reinit_count,
    })
    out = {"initialized": True, "task_id": task["task_id"], "lane": lane,
           "state_dir": str(sroot), "sealed_files": sorted(sealed),
           "reinit_count": reinit_count,
           "config_surface_files": sorted(state["init_config_surface"])}
    if guard:
        out["production_guard"] = guard
    return _emit(out)


def cmd_dispatch(args):
    ws = str(Path(args.workspace).resolve())
    task = load_task(args.task)
    sroot = _state_root(ws, args.state_dir)
    state = _load_state(sroot)
    check_state_identity(state, task, ws, sroot)
    if state["accepted"]:
        raise SystemExit(_emit({"error": "task already accepted"}, 1))
    if len(state["dispatches"]) >= state["budget"]["max_dispatches"]:
        _refuse(sroot, "dispatch", {
            "error": "dispatch budget exhausted",
            "dispatches": len(state["dispatches"])})
    # Provider-failure circuit breaker (#75, folded into M1): three trailing
    # failures with the same provider:<status> fingerprint means the provider
    # is down for this lane — burning more dispatch budget into the same
    # wall is the 2026-08-28 incident class (five dispatches into timeouts/
    # 429 storms before a scripted approach finished the run). The gate
    # opens via an explicit, counted --reset-provider-gate (the
    # refuse-unless-explicit pattern), and clears implicitly when a verify
    # goes green (the task progressed) or the lane legitimately changed.
    reset_gate = bool(getattr(args, "reset_provider_gate", False))
    if reset_gate:
        state["provider_gate_resets"] = int(
            state.get("provider_gate_resets", 0)) + 1
        _write_json_atomic(_state_path(sroot), state)
    else:
        recent = state["failures"][-3:]
        if (len(recent) == 3
                and all(f.get("kind") == "provider_or_tool" for f in recent)
                and len({f.get("fingerprint") for f in recent}) == 1):
            _refuse(sroot, "dispatch", {
                "error": "provider_circuit_open",
                "fingerprint": recent[-1]["fingerprint"],
                "consecutive_failures": 3,
                "hint": "the provider is failing repeatedly for this lane; "
                        "switch lane/provider, or re-run dispatch with "
                        "--reset-provider-gate as a reviewed decision "
                        "(counted on state)",
            })
    # A6 (#73): orphan surfacing is ADVISORY — fields in the JSON output only.
    # Neither dispatch nor status refuses on orphans: blocking would wedge
    # every legal dispatch after any crash. Age beyond the derived runner
    # breaker (timeout_stack.runner_breaker_s, #108) means the open entry
    # cannot belong to a live dispatch
    # of THIS run's budget, so it is marked orphaned in the journal
    # (append-only, never rewritten) and stops re-reporting once acked.
    journal_ceiling = _timeout_stack().runner_breaker_s(
        state["budget"]["timeout_s"])
    journal_state = "files" if _journal_store(sroot) is None else "ok"
    orphans = []
    try:
        journal_open = _journal_open(sroot)
    except JournalUnreadable as exc:
        journal_open = {}          # advisory only; the state is named below
        journal_state = exc.state
    if journal_state in ("stale", "unreadable"):
        # R9: an open set nobody can read blocks the spawn, by name, as JSON;
        # nothing is swept and nothing is spawned on an unknown journal
        _refuse(sroot, "dispatch", {
            "error": "journal_unreadable",
            "journal_state": journal_state,
            "detail": "the store's board cannot be read, so the open set is "
                      "unknown; no worker is spawned until a governor ticks",
            "requires": "a fresh snapshot (run `loopctl tick`)"})
    for did, e in sorted(journal_open.items()):
        started = _ts_to_epoch(e.get("at"))
        if started is not None and time.time() - started > journal_ceiling:
            orphans.append(_journal_append(sroot, {
                "event": "dispatch_orphaned", "orphaned_dispatch_id": did,
                "agent": e.get("agent"), "age_seconds":
                    round(time.time() - started),
            }))
    dispatch_seq = len(state["dispatches"])
    # A1 (#73): a dispatch_id minted per dispatch; open and finished repeat it,
    # so concurrent runners sharing a state dir stay unambiguous.
    dispatch_id = str(uuid.uuid4())
    # #115: housekeeping at dispatch start, while this dispatch's own scratch
    # dir does not exist yet — homes that are still referenced (this task's
    # dispatches, whose wire logs the leader meters from) and anything young
    # enough to belong to a live dispatch are kept; see sweep_orphan_homes.
    # Best-effort: the result is reported, never fatal.
    scratch_sweep = _sweep_scratch(sroot, state, dispatch_id)
    # Production-runner guard, enforced again at dispatch (defense in depth —
    # the task file may have changed since init).
    preflight_ages = None
    is_prod, matched = production_guard(task)
    if is_prod and state["lane"] == "flash" and not state.get("lane_override"):
        _refuse(sroot, "dispatch", {
            "error": "flash_lane_forbidden_production_runner",
            "detail": "state lane is flash for a production-runner task and no "
                      "explicit `lane` override was recorded at init; set an "
                      "explicit `lane` in the task file and re-init.",
            "matched_patterns": matched,
        })
    if is_prod:
        # Leader-side preflight mandate: the deterministic probe (doctor /
        # battery / dry-run) must have RUN before a worker is spent — discovery
        # is what probes are for, not what dispatch budgets are for. An absent
        # or empty receipt list refuses exactly like a missing file.
        receipts = task.get("preflight_receipts", [])
        if not isinstance(receipts, list):
            raise SystemExit(_emit({"error": "preflight_receipts must be a list of file paths"}, 3))
        missing = [p for p in receipts if not Path(str(p)).expanduser().is_file()]
        if not receipts or missing:
            _refuse(sroot, "dispatch", {
                "error": "preflight_receipt_required",
                "missing": missing,
                "hint": "run the orchestrator's own preflight (doctor/battery/"
                        "dry-run) and list the resulting log/report paths in "
                        "the task file's `preflight_receipts` array",
            })
        # Existence alone is satisfied by `touch`. These receipts are authored
        # by the leader — the trusted party here — so hashing them would
        # defend against nobody. What existence cannot catch is LAST WEEK's
        # receipt being replayed for today's run; age is the check with teeth.
        max_age = state["budget"].get("max_preflight_age_s", 86400)
        now = time.time()
        ages = {str(q): round(now - Path(str(q)).expanduser().stat().st_mtime)
                for q in receipts}
        stale = sorted(k for k, v in ages.items() if v > max_age)
        if stale:
            _refuse(sroot, "dispatch", {
                "error": "preflight_receipt_stale",
                "stale": stale,
                "ages_seconds": ages,
                "max_age_seconds": max_age,
                "hint": "re-run the preflight; these receipts predate the "
                        "allowed window (override with "
                        "budget.max_preflight_age_s)",
            })
        preflight_ages = ages
    agent_map = dict(DEFAULT_AGENT_MAP)
    if args.agent_map:
        agent_map.update(_load_json(args.agent_map, "agent map"))
    delegate_py = resolve_delegate(args.delegate)
    agent = agent_map[state["lane"]]
    # A1 (#73): journal the dispatch BEFORE spawning (fsync'd), so a runner
    # that dies mid-spawn still leaves evidence; the matching
    # dispatch_finished carries the same dispatch_id.
    open_rec = _journal_append(sroot, {
        "event": "dispatch_open", "task_id": state["task_id"],
        "dispatch_id": dispatch_id, "dispatch_seq": dispatch_seq,
        "agent": agent,
        "timeout_s": state["budget"]["timeout_s"], "runner_pid": os.getpid(),
    }, strict=True)
    heartbeat_count = [0]
    # #105: payload progress drain state. The heartbeat file is runner-owned
    # and local; reads are bounded and every failure downgrades to a status
    # string (#109: abstain + report — this never raises, never kills).
    hb_file = _heartbeat_file(sroot, dispatch_id)
    hb_file.parent.mkdir(parents=True, exist_ok=True)
    hb = _heartbeat_module()
    progress = {"count": 0, "last_epoch": None,
                "status": "unavailable" if hb is None else "absent"}

    def _drain_payload_progress():
        if hb is None:
            return
        try:
            rec, status = hb.read_latest(str(hb_file))
        except Exception:
            progress["status"] = "unreadable"
            return
        progress["status"] = status
        if rec is None:
            return
        epoch = rec.get("epoch")
        if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
            if progress["last_epoch"] is not None and epoch <= progress["last_epoch"]:
                return  # already journaled (dedupe across drains)
            progress["last_epoch"] = epoch
        progress["count"] += 1
        _journal_append(sroot, {
            "event": "dispatch_progress", "dispatch_id": dispatch_id,
            "payload_seq": rec.get("seq"), "payload_pid": rec.get("pid"),
            "stage": rec.get("stage"), "sub_stage": rec.get("sub_stage"),
            "counters": rec.get("counters") or {},
            "payload_ts": rec.get("ts"),
        })

    def _heartbeat():
        # A5 (#73): alive-but-slow vs dead must be distinguishable within one
        # heartbeat interval, not one full timeout.
        heartbeat_count[0] += 1
        _journal_append(sroot, {
            "event": "dispatch_heartbeat", "dispatch_id": dispatch_id,
            "beat": heartbeat_count[0],
        })
        _drain_payload_progress()

    t0 = time.monotonic()
    # TOOL-036: per-dispatch terminate-request path (uuid-named; the runner
    # unlinks before spawn as stale-file defense).
    req_path = str(sroot / f"{dispatch_id}.terminate")

    def _termination(outcome):
        # TOOL-036: for_dispatch_id, NOT dispatch_id — _journal_open
        # (:674-685) masks any earlier record sharing dispatch_id, and
        # dispatch_open must stay visible until dispatch_finished pairs it.
        _journal_append(sroot, {
            "event": "dispatch_termination_requested",
            "for_dispatch_id": dispatch_id,
            "task_id": state["task_id"],
            "reason": "delegate_wrapper_timeout",
            "outcome": outcome,
        })

    # Opt-in resume-handoff (owner directive 2026-09-30): a task file that
    # declares "resume": true makes dispatch #2+ continue the prior child
    # session (its recorded child_session_id), so worker context survives
    # the dispatch caps. Every task without the flag is unchanged.
    resume_from = None
    child_home = None
    if task.get("resume"):
        child_home = os.path.join(sroot, "child-home")
        try:
            journal_path = os.path.join(sroot, "journal.jsonl")
            with open(journal_path, encoding="utf-8") as jf:
                for line in reversed(jf.readlines()[-5000:]):
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (rec.get("event") == "dispatch_finished"
                            and rec.get("child_session_id")
                            and rec.get("task_id") == state["task_id"]
                            and rec.get("child_home") == child_home):
                        resume_from = rec["child_session_id"]
                        break
        except OSError:
            resume_from = None
    envelope = run_delegate(delegate_py, agent, ws, task["prompt"],
                            state["budget"]["timeout_s"],
                            on_heartbeat=_heartbeat, dispatch_id=dispatch_id,
                            heartbeat_file=str(hb_file),
                            request_file=req_path, on_termination=_termination,
                            resume_from=resume_from, child_home=child_home)
    wall = time.monotonic() - t0
    envelope_status = envelope.get("status")
    # TOOL-033: a detached report is a custody state, not a failure — it must
    # not count against max_stagnant or trip the provider circuit breaker,
    # and no budget clock follows the payload into its detached life.
    detached = envelope_status == "payload_running_detached"
    state["dispatches"].append({
        "agent": agent, "status": envelope_status,
        "dispatch_id": dispatch_id, "detached": detached,
        "child_pid": envelope.get("child_pid"),
        "duration_seconds": envelope.get("duration_seconds", wall),
        "child_session_id": envelope.get("child_session_id"),
        "child_home": envelope.get("child_home"),
        # TOOL-035: condition-kill evidence travels with the run record.
        "kill_evidence": envelope.get("kill_evidence"),
        # TOOL-036: who terminated the payload tree (or "none").
        "kill_authority": envelope.get("kill_authority"),
        # Which preflight evidence authorised this dispatch, and how old it
        # was — the check previously left no trace at all.
        "preflight_ages_seconds": preflight_ages,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    if envelope_status not in ("completed", "failed", "payload_running_detached"):
        state["failures"].append({
            "kind": "provider_or_tool",
            "fingerprint": f"provider:{envelope_status}",
            "at": state["dispatches"][-1]["at"],
        })
    _write_json_atomic(_state_path(sroot), state)
    # A1 (#73): the open entry is closed with the envelope result — including
    # the provider/tool failure statuses, so a timeout or internal_error
    # leaves a finished pair, not a dangling open.
    _drain_payload_progress()  # final drain: fast workers beat the 10s tick
    _journal_append(sroot, {
        "event": "dispatch_finished", "dispatch_id": dispatch_id,
        "task_id": state["task_id"], "dispatch_seq": dispatch_seq,
        "agent": agent, "envelope_status": envelope_status,
        "detached": detached,
        "duration_seconds": round(envelope.get("duration_seconds") or wall, 3),
        "heartbeats": heartbeat_count[0],
        "child_session_id": envelope.get("child_session_id"),
        "child_home": envelope.get("child_home"),
        "kill_evidence": envelope.get("kill_evidence"),
        "kill_authority": envelope.get("kill_authority"),
        # #105: additive payload-progress summary (existing keys unchanged).
        "payload_heartbeats": progress["count"],
        "payload_heartbeat_status": progress["status"],
    })
    cls, rec = classify_and_recommend(state, state["lane"])
    if _journal_store(sroot) is not None:
        out_extra = {"journal_source": "control.db",
                     "journal_state": journal_state}
    else:
        out_extra = {}
    if detached:
        rec = {"action": "monitor_detached",
               "note": "payload outlives the dispatch budget by design; "
                       "accept refuses until --allow-detached-payload"}
    return _emit(dict({
        "dispatched": True, "agent": agent, "lane": state["lane"],
        "envelope_status": envelope_status,
        "child_session_id": envelope.get("child_session_id"),
        "child_home": envelope.get("child_home"),
        "detached": detached, "child_pid": envelope.get("child_pid"),
        "failure_class": cls, "recommendation": rec,
        # A6 (#73): advisory only — see the sweep comment above.
        "journal_orphans": [o["orphaned_dispatch_id"] for o in orphans],
        # #115: what the dispatch-start housekeeping did (advisory).
        "scratch_sweep": scratch_sweep,
        "dispatch_id": dispatch_id,
    }, **out_extra))


def cmd_verify(args):
    """#109: any workspace measurement inside verify is budgeted; on expiry
    the refusal is a red receipt, exactly like verifier_timeout — accept
    then refuses on 'receipt not green' until a verify completes."""
    try:
        return _cmd_verify_impl(args)
    except MeasurementTimeout as e:
        ws = str(Path(args.workspace).resolve())
        task = load_task(args.task)
        sroot = _state_root(ws, args.state_dir)
        receipt = {
            "task_id": task["task_id"], "passed": False,
            "rejected": "measurement_timeout",
            "detail": f"{e.what} exceeded the measurement budget "
                      f"({MEASUREMENT_BUDGET_S}s); refusing to issue a "
                      f"receipt over an unmeasured tree (#109)",
            "dispatch_seq": len(_load_state(sroot).get("dispatches", [])),
            "verifier_argv": task["verifier"]["argv"],
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        _write_json_atomic(_receipt_path(sroot, task["task_id"]), receipt)
        _refuse(sroot, "verify", receipt)


def _cmd_verify_impl(args):
    ws = str(Path(args.workspace).resolve())
    task = load_task(args.task)
    sroot = _state_root(ws, args.state_dir)
    state = _load_state(sroot)
    check_state_identity(state, task, ws, sroot)
    # R9: a store whose board cannot be read is refused by name as JSON,
    # before any measurement is spent on a tree nobody can vouch for
    journal_state, journal_view = _journal_view(sroot)
    if journal_state in ("stale", "unreadable"):
        _refuse(sroot, "verify", {"error": "journal_unreadable",
                                  "journal_state": journal_state,
                                  "detail": journal_view})
    # TOOL-033: the verifier runs on its own budget. Pre-split states carry
    # no verify_timeout_s; they keep the legacy behavior exactly (timeout_s).
    verify_timeout_s = state["budget"].get("verify_timeout_s",
                                           state["budget"]["timeout_s"])

    # A verifier that passes on the UNMODIFIED init tree has no discriminating
    # power: it will pass whatever the worker does, so acceptance means
    # nothing. The repo's own guard fixture is that shape --
    # ["{python}", "-c", "print('ok')"].
    #
    # Deliberately NOT done by running the verifier at init. That writes a
    # receipt, and cmd_accept never consults len(state["dispatches"]), so
    # init -> accept would succeed with ZERO dispatches on exactly the task
    # class this detects; a red baseline would also seed state["failures"] and
    # pull a lateral switch forward by one dispatch. Instead, recognise the
    # baseline when it happens naturally: if the tree has not moved since init,
    # THIS verify already is the baseline run. Costs nothing, and gives
    # init_tree_sig -- written at init and previously read nowhere -- a reader.
    pre_tree_sig = _measure_with_deadline(lambda: tree_signature(ws), MEASUREMENT_BUDGET_S, "tree_signature")
    baseline_tree = (state.get("init_tree_sig") is not None
                     and pre_tree_sig == state["init_tree_sig"])

    # #18: no NEW or REMOVED verification-affecting files since init.
    now_surface = _measure_with_deadline(lambda: config_surface(ws), MEASUREMENT_BUDGET_S, "config_surface")
    added = sorted(set(now_surface) - set(state["init_config_surface"]))
    removed = sorted(set(state["init_config_surface"]) - set(now_surface))
    if added or removed:
        receipt = {"task_id": task["task_id"], "passed": False,
                   "rejected": "config_surface_changed",
                   "added": added, "removed": removed,
                   "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _write_json_atomic(_receipt_path(sroot, task["task_id"]), receipt)
        _refuse(sroot, "verify", receipt)

    # TOOL-014: restore any MODIFIED verification input from the sealed copy
    # (reset modified inputs before testing) and flag the tamper on the receipt.
    restored = []
    for rel, sealed_hash in state.get("sealed", {}).items():
        cur = Path(ws) / rel
        if not cur.is_file() or _sha256_file(cur) != sealed_hash:
            shutil.copy2(Path(sroot) / "sealed" / rel, cur)
            restored.append(rel)

    # B3: the pinned contract outranks the live task file.
    pinned = state.get("verifier")
    if pinned is not None and pinned != task["verifier"]:
        receipt = {"task_id": task["task_id"], "passed": False,
                   "rejected": "verifier_changed_since_init",
                   "pinned_argv": pinned.get("argv"),
                   "task_file_argv": task["verifier"].get("argv"),
                   "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _write_json_atomic(_receipt_path(sroot, task["task_id"]), receipt)
        _refuse(sroot, "verify", receipt)

    # B4: a pinned argv is still worthless if the module it names can be
    # resolved out of the workspace instead.
    shadowed = module_shadow_check(task, ws, sroot)
    if shadowed:
        receipt = {"task_id": task["task_id"], "passed": False,
                   "rejected": "module_shadow_detected",
                   "shadowed": shadowed,
                   "detail": "workspace files shadow a module the verifier "
                             "imports via -m; the workspace is sys.path[0]",
                   "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _write_json_atomic(_receipt_path(sroot, task["task_id"]), receipt)
        _refuse(sroot, "verify", receipt)

    argv = [sys.executable if a == "{python}" else a for a in task["verifier"]["argv"]]
    # A05 (#83 M2 slice): the verifier runs in a sanitized environment. An
    # inherited PYTHONOPTIMIZE strips every assert in the verifier — a
    # failing exam silently passes (reproduced in the 2026-09-07 review);
    # PYTHONSTARTUP would inject arbitrary code into a bare `python` start.
    # PYTHONDONTWRITEBYTECODE prevents stale .pyc reuse (the full fresh-
    # cache namespace is M2-proper; this closes the env door).
    verifier_env = verifier_environment()
    try:
        with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as tf:
            r = subprocess.run(argv, cwd=ws, stdout=tf, stderr=subprocess.STDOUT,
                               timeout=verify_timeout_s,
                               env=verifier_env)
            tf.seek(0)
            output = tf.read()
    except subprocess.TimeoutExpired:
        # A01 (#83 M1): a verifier timeout is a REFUSED receipt, never a
        # crash. The pre-fix behavior — the exception propagating, state
        # untouched — left the previous green receipt in place, so
        # verify(green) -> verify(timeout) -> accept certified work whose
        # latest verification never finished. The red receipt below
        # invalidates that path: accept now refuses on "receipt not green".
        receipt = {
            "task_id": task["task_id"],
            "passed": False,
            "rejected": "verifier_timeout",
            "verifier_exit": None,
            "verify_timeout_s": verify_timeout_s,
            "dispatch_seq": len(state["dispatches"]),
            "verifier_argv": task["verifier"]["argv"],
            "tree_sig": _measure_with_deadline(lambda: tree_signature(ws), MEASUREMENT_BUDGET_S, "tree_signature"),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        _write_json_atomic(_receipt_path(sroot, task["task_id"]), receipt)
        _refuse(sroot, "verify", {
            "error": "verifier_timeout",
            "detail": "the verifier exceeded the task's timeout "
                      "budget; this refusal replaces any earlier "
                      "receipt, so acceptance is blocked until a "
                      "verify completes",
            "verify_timeout_s": verify_timeout_s,
            "receipt": receipt})
    except OSError as exc:
        # A01 companion: the verifier could not launch at all (missing
        # interpreter/binary) — same refused-receipt contract.
        receipt = {
            "task_id": task["task_id"],
            "passed": False,
            "rejected": "verifier_launch_failed",
            "verifier_exit": None,
            "launch_error": type(exc).__name__,
            "dispatch_seq": len(state["dispatches"]),
            "verifier_argv": task["verifier"]["argv"],
            "tree_sig": _measure_with_deadline(lambda: tree_signature(ws), MEASUREMENT_BUDGET_S, "tree_signature"),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        _write_json_atomic(_receipt_path(sroot, task["task_id"]), receipt)
        _refuse(sroot, "verify", {
            "error": "verifier_launch_failed",
            "launch_error": type(exc).__name__,
            "receipt": receipt})
    passed = r.returncode == 0
    receipt = {
        "task_id": task["task_id"],
        "passed": passed,
        "verifier_exit": r.returncode,
        "verifier_output_hash": _sha256_bytes(output.encode("utf-8")),
        "verifier_restored": restored,
        "tamper_detected": bool(restored),
        # Binds the receipt to the dispatch it describes, so a later dispatch
        # cannot be accepted on an earlier green receipt.
        "dispatch_seq": len(state["dispatches"]),
        # A green receipt now says WHAT was verified, not only which tree.
        "verifier_argv": task["verifier"]["argv"],
        # The tree had not moved since init when this verifier ran...
        "baseline_tree": baseline_tree,
        # ...and it passed anyway, so it cannot distinguish done from undone.
        # Reported, never enforced: some tasks legitimately pass at init
        # ("add a test that ..."), so this is evidence for the leader, not a
        # gate. Recorded per task, it becomes its own frequency measurement.
        "verifier_nondiscriminating": bool(baseline_tree and passed),
        "tree_sig": _measure_with_deadline(lambda: tree_signature(ws), MEASUREMENT_BUDGET_S, "tree_signature"),
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _write_json_atomic(_receipt_path(sroot, task["task_id"]), receipt)
    if not passed:
        state["failures"].append({
            "kind": "execution",
            "fingerprint": normalize_failure(output),
            "at": receipt["at"],
        })
        _write_json_atomic(_state_path(sroot), state)
        cls, rec = classify_and_recommend(state, state["lane"])
        receipt["failure_class"] = cls
        receipt["recommendation"] = rec
        # The red receipt carries no rejection class, so name the refusal here
        # rather than journaling reason: null for the commonest verify outcome.
        _refuse(sroot, "verify", {"reason": "verifier_failed", **receipt})
    elif state["failures"]:
        # A06 (#83 M1): a green verify clears the failure history ("a pass clears the
        # stagnation run") — without it here, failures from BEFORE a green
        # verify survived and counted toward a later stagnation switch,
        # ordering a lateral switch on a task that was actually progressing.
        # It also implicitly clears the provider circuit breaker: green
        # verification is the definition of "the task progressed".
        state["failures"] = []
        _write_json_atomic(_state_path(sroot), state)
    return _emit(receipt, 0)


def cmd_accept(args):
    ws = str(Path(args.workspace).resolve())
    task = load_task(args.task)
    sroot = _state_root(ws, args.state_dir)
    state = _load_state(sroot)
    check_state_identity(state, task, ws, sroot)
    # A02-lite (#83 M1): acceptance refuses while a dispatch is in flight.
    # The journal's dispatch_open entries (fsync'd before spawn, #73/A1) are
    # the live-writer signal: an open entry younger than the derived runner
    # breaker (timeout_stack.runner_breaker_s, #108) means a worker may be
    # mutating the tree RIGHT
    # NOW — accepting mid-write certifies a tree that is still changing.
    # Older open entries are orphans (advisory per #73), not live writers.
    # The residual race (dispatch finishing between this check and the
    # state write below) is M1-proper's transactional-store territory; this
    # closes the reproduction: accept during a live writer.
    try:
        _open = _journal_open(sroot)
    except JournalUnreadable as exc:
        _refuse(sroot, "accept", {"error": "journal_unreadable",
                                  "journal_state": exc.state,
                                  "detail": exc.view})
    _ceiling = _timeout_stack().runner_breaker_s(
        state.get("budget", {}).get("timeout_s", DEFAULT_BUDGET["timeout_s"]))
    _live = sorted(
        did for did, e in _open.items()
        if (_t := _ts_to_epoch(e.get("at"))) is not None
        and time.time() - _t <= _ceiling)
    if _live:
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": "dispatch_in_flight: a dispatch is currently open for "
                      "this task's journal; the tree may be mutating under "
                      "this acceptance",
            "live_dispatch_ids": _live,
            "hint": "wait for the dispatch to finish (status shows it), or "
                    "journal --ack <id> if it is a confirmed orphan",
        })
    # TOOL-033: a detached payload outlived its dispatch budget — its journal
    # pair is closed, but the payload may still be mutating the tree. Same
    # refuse-unless-explicit-override pattern as --allow-zero-dispatch.
    _detached = sorted(str(d.get("dispatch_id"))
                       for d in state.get("dispatches", [])
                       if d.get("detached"))
    if _detached and not getattr(args, "allow_detached_payload", False):
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": "detached_payload_in_flight: a dispatch's payload is "
                      "running detached; the tree may be mutating under this "
                      "acceptance",
            "detached_dispatch_ids": _detached,
            "hint": "confirm the detached payload has finished (status lists "
                    "it under detached_dispatch_ids), then re-run accept "
                    "with --allow-detached-payload as a reviewed decision "
                    "(counted on state)",
        })
    rp = _receipt_path(sroot, task["task_id"])
    if not rp.is_file():
        _refuse(sroot, "accept",
                {"accepted": False, "reason": "no receipt; run verify"})
    receipt = _load_json(rp, "receipt")
    if not receipt.get("passed"):
        _refuse(sroot, "accept", {"accepted": False,
                                  "reason": "receipt not green",
                                  "receipt": receipt})
    # Restore-and-flag (TOOL-014) had no consumer: a receipt carrying
    # tamper_detected was accepted silently, which makes the whole ATIF design
    # decorative at the only point where it matters. A tampered verification
    # surface is not acceptable evidence. Recoverable, not terminal -- the
    # restore already made the files match the seal, so re-verifying yields a
    # clean receipt.
    if receipt.get("tamper_detected"):
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": "tamper_detected: verification inputs were restored at "
                      "verify; re-verify on the restored tree before accepting",
            "verifier_restored": receipt.get("verifier_restored", []),
            "receipt": receipt,
        })
    # A dispatch after a green verify left the receipt untouched, so
    # verify -> dispatch -> accept was gated by tree_sig alone. When the second
    # dispatch changes no bytes the signature does not move and the FIRST
    # dispatch's receipt authorises the accept -- issue #17's sticky-flag
    # defect. The receipt must describe the current dispatch count.
    seq = receipt.get("dispatch_seq")
    if seq is not None and seq != len(state["dispatches"]):
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": "stale_receipt: dispatches occurred after verification",
            "receipt_dispatch_seq": seq,
            "current_dispatches": len(state["dispatches"]),
        })
    try:
        current = _measure_with_deadline(
            lambda: tree_signature(ws), MEASUREMENT_BUDGET_S, "tree_signature")
    except MeasurementTimeout as e:
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": f"measurement_timeout: {e.what} exceeded the "
                      f"measurement budget ({MEASUREMENT_BUDGET_S}s); "
                      f"refusing rather than certifying an unmeasured tree "
                      f"(#109: acceptance paths fail closed)",
        })
    if current != receipt["tree_sig"]:
        # #17: the green receipt no longer describes this tree.
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": "stale_receipt: tree mutated after verification",
            "receipt_tree_sig": receipt["tree_sig"],
            "current_tree_sig": current,
        })
    # A3 (#73): evidence must GATE, not just echo. Visibility at record time
    # was the status quo and the S4 zero-dispatch acceptance shipped anyway.
    # A receipt with dispatch_seq == 0 that is also nondiscriminating cannot
    # tell done from undone, so acceptance on it is a reviewed decision, not a
    # silent one — the codebase's established refuse-unless-explicit-override
    # pattern (--reinit; lane override), with the override counted on state.
    if (receipt.get("dispatch_seq") == 0
            and receipt.get("verifier_nondiscriminating")
            and not getattr(args, "allow_zero_dispatch", False)):
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": "zero_dispatch_nondiscriminating_receipt: the verifier "
                      "went green on the unmodified init tree with zero "
                      "dispatches, so acceptance carries no worker evidence. "
                      "Re-run with --allow-zero-dispatch if that is a "
                      "reviewed decision (counted on state).",
            "receipt": receipt,
        })
    # T2 (escalation audit 2026-10-29): the gate above only fires at
    # dispatch_seq == 0, so a nondiscriminating green WITH a dispatch sailed
    # through accept — audit S1-g, "the single cleanest trigger in the
    # session": verify returned passed:true AND verifier_nondiscriminating:true
    # at dispatch_seq 1 and empty/absent worker evidence was accepted anyway.
    # A dispatch does not make a nondiscriminating verifier discriminating: the
    # receipt still cannot tell done from undone, at ANY dispatch count. Same
    # refuse-unless-explicit-override pattern, with its own counted override so
    # --allow-zero-dispatch keeps its narrow meaning.
    if receipt.get("verifier_nondiscriminating") and not (
            getattr(args, "allow_nondiscriminating", False)
            or (receipt.get("dispatch_seq") == 0
                and getattr(args, "allow_zero_dispatch", False))):
        _refuse(sroot, "accept", {
            "accepted": False,
            "reason": "nondiscriminating_receipt: the verifier went green on a "
                      "tree it cannot distinguish from the init tree "
                      "(verifier_nondiscriminating: true) at dispatch_seq "
                      f"{receipt.get('dispatch_seq')}; worker dispatches do not "
                      "make a nondiscriminating verifier discriminating. "
                      "Re-run verify against a verifier that fails on the "
                      "undone tree, or re-run accept with "
                      "--allow-nondiscriminating as a reviewed decision "
                      "(counted on state).",
            "receipt": receipt,
        })
    state["accepted"] = True
    state["accepted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    # Acceptance provenance: state["accepted"] was a bare bool, so the evidence
    # acceptance consumed became unidentifiable as soon as the receipt rotated.
    # Record which receipt was read, its hash, and whether worker evidence
    # existed at all. A zero-dispatch accept is legal by design, so this is
    # recorded, never enforced.
    state["receipt_path"] = str(rp)
    state["receipt_sha256"] = _sha256_file(rp)
    state["accepted_with_dispatch"] = len(state["dispatches"]) > 0
    if getattr(args, "allow_zero_dispatch", False):
        state["allow_zero_dispatch_count"] = int(
            state.get("allow_zero_dispatch_count", 0)) + 1
    if getattr(args, "allow_nondiscriminating", False):
        state["allow_nondiscriminating_count"] = int(
            state.get("allow_nondiscriminating_count", 0)) + 1
    if getattr(args, "allow_detached_payload", False):
        state["allow_detached_payload_count"] = int(
            state.get("allow_detached_payload_count", 0)) + 1
    _write_json_atomic(_state_path(sroot), state)
    return _emit({"accepted": True, "task_id": task["task_id"],
                  "receipt": receipt})


# ── metering (record) ───────────────────────────────────────────────────

def load_pricing(path):
    """Same inline-map format as evals/meter.py's load_pricing."""
    pricing = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = re.match(r"^([\w/.-]+):\s*\{(.+)\}\s*$", stripped)
        if not m:
            continue
        fields = {}
        for part in m.group(2).split(","):
            kv = part.split(":")
            if len(kv) == 2:
                fields[kv[0].strip()] = float(kv[1].strip())
        if {"input", "cached_input", "output"} <= fields.keys():
            pricing[m.group(1)] = fields
    return pricing


_USAGE_FIELDS = ("inputOther", "output", "inputCacheRead", "inputCacheCreation")


def scan_usage_records(wire_path):
    """Sum usage.record events in one wire.jsonl, separating KNOWN from
    UNKNOWN (A13, #83 M3: missing/truncated usage is unknown, never free).

    meter.py idiom: usage.record only — step.end also carries usage and would
    double-count. Returns (records, totals, problems):

    - a line that does not parse counts as ``unparseable_lines`` (the torn-
      write shape a killed child leaves behind);
    - a usage.record whose usage block is not an object carrying all four
      numeric token fields, or that names no model, counts as
      ``malformed_records`` and contributes NOTHING to totals — the absence
      of numbers must not be read as a zero-priced call;
    - only well-formed records feed totals.
    """
    totals = {}
    records = 0
    problems = {"unparseable_lines": 0, "malformed_records": 0}
    for line in Path(wire_path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            problems["unparseable_lines"] += 1
            continue
        if evt.get("type") != "usage.record":
            continue
        model = evt.get("model")
        usage = evt.get("usage")
        if (not isinstance(model, str) or not model
                or not isinstance(usage, dict)
                or not all(isinstance(usage.get(k), (int, float))
                           and not isinstance(usage.get(k), bool)
                           for k in _USAGE_FIELDS)):
            problems["malformed_records"] += 1
            continue
        records += 1
        bucket = totals.setdefault(model, {"inputOther": 0, "output": 0,
                                           "inputCacheRead": 0,
                                           "inputCacheCreation": 0})
        for k in bucket:
            bucket[k] += usage[k]
    return records, totals, problems


def sum_usage_records(wire_path):
    """Compat 2-tuple over scan_usage_records (S6 cross-checks this shape)."""
    records, totals, _problems = scan_usage_records(wire_path)
    return records, totals


def price_tokens(totals, pricing):
    """USD per model: (inputOther + cacheCreation) at input price,
    cacheRead at cached price, output at output price."""
    by_model = {}
    for model, t in totals.items():
        p = pricing.get(model)
        if p is None:
            by_model[model] = None
            continue
        by_model[model] = round(
            (t["inputOther"] + t["inputCacheCreation"]) * p["input"] / 1e6
            + t["inputCacheRead"] * p["cached_input"] / 1e6
            + t["output"] * p["output"] / 1e6, 6)
    known = [v for v in by_model.values() if v is not None]
    return by_model, (round(sum(known), 6) if len(known) == len(by_model) else None)


def _receipt_flag(sroot, task_id, field="tamper_detected"):
    """A boolean flag from the task's receipt, or None when there is none."""
    rp = _receipt_path(sroot, task_id)
    if not rp.is_file():
        return None
    try:
        return bool(json.loads(rp.read_text(encoding="utf-8")).get(field))
    except (OSError, json.JSONDecodeError):
        return None


def cmd_record(args):
    ws = str(Path(args.workspace).resolve())
    task = load_task(args.task)
    sroot = _state_root(ws, args.state_dir)
    state = _load_state(sroot)
    check_state_identity(state, task, ws, sroot)
    # A13's "an unobserved call is never $0" guard lived inside `if args.wire:`,
    # so a task asked to meter (--pricing given) but handed no usage trail wrote
    # a row the guard could never see. `--pricing` is the request to meter, so
    # that combination fails closed here. A dispatched task with NEITHER flag is
    # a flat-rate or unspecified record (a subscription worker is
    # dispatched with no per-token usage) and stays legal: $0 there is
    # the truth, not cost-blindness. A wire that carries no usage.record still
    # records usage_unknown rather than $0.
    if state["dispatches"] and not args.wire and args.pricing:
        raise SystemExit(_emit({
            "error": "wire_required_for_dispatched_task",
            "detail": "you passed --pricing but no --wire; the task has "
                      "dispatches and no usage trail to price, so the row "
                      "would claim a cost it never measured (A13). Pass the "
                      "dispatches' wire.jsonl; a wire holding no usage.record "
                      "records usage_unknown instead of $0.",
            "dispatches": len(state["dispatches"]),
        }, 1))
    row = {
        "task_id": task["task_id"],
        "lane": state["lane"],
        "dispatches": len(state["dispatches"]),
        "agents_used": sorted({d["agent"] for d in state["dispatches"]}),
        "accepted": state["accepted"],
        "tamper_detected": _receipt_flag(sroot, task["task_id"]),
        "verifier_nondiscriminating": _receipt_flag(
            sroot, task["task_id"], "verifier_nondiscriminating"),
        "failures": len(state["failures"]),
        "wall_time_seconds": round(sum(
            d.get("duration_seconds") or 0 for d in state["dispatches"]), 3),
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if args.wire:
        records = 0
        totals = {}
        problems = {"unparseable_lines": 0, "malformed_records": 0}
        for wire in args.wire:
            n, t, p = scan_usage_records(wire)
            records += n
            problems["unparseable_lines"] += p["unparseable_lines"]
            problems["malformed_records"] += p["malformed_records"]
            for model, bucket in t.items():
                agg = totals.setdefault(model, {"inputOther": 0, "output": 0,
                                                "inputCacheRead": 0,
                                                "inputCacheCreation": 0})
                for k in agg:
                    agg[k] += bucket[k]
        row["usage_records"] = records
        row["tokens_by_model"] = totals
        # A13 (#83 M3): missing, unreadable, truncated or incomplete expected
        # usage is UNKNOWN, never free — an unobserved call must not be
        # recorded as $0. Dispatches happened but no usage.record survived, or
        # a record/wire line was malformed: the total is null, the row says
        # why, and the valid per-model partials stay visible.
        row["usage_unknown"] = bool(
            problems["unparseable_lines"] or problems["malformed_records"]
            or (records == 0 and len(state["dispatches"]) > 0))
        if row["usage_unknown"]:
            row["usage_problems"] = problems
        if args.pricing:
            by_model, total = price_tokens(totals, load_pricing(args.pricing))
            row["cost_usd_by_model"] = by_model
            row["api_cost_usd"] = (None if row["usage_unknown"] or total is None
                                   else total)
    out = Path(sroot) / "tasks.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")
    return _emit({"recorded": True, "row": row, "log": str(out)})


def cmd_status(args):
    ws = str(Path(args.workspace).resolve())
    sroot = _state_root(ws, args.state_dir)
    state = _load_state(sroot)

    # C2 (#73), amended A2/A6: a one-shot dead-run detector. The overnight
    # stall (issue #73, S1) looked like nothing at all from the wire: no
    # process, no events, no error. A resumed leader gets the same silence;
    # this gives it a verdict instead.
    #
    # Stall clock: dispatch-lifecycle journal records only (open / finished /
    # heartbeat). Bookkeeping records (task_init on reinit) are real actions
    # but not dispatch progress — an auto-refreshing clock would let a reinit
    # loop mask a dead run forever. Missing journal (pre-#73 states) reads as
    # an empty journal, never an error. Orphaned entries (dispatch_open with
    # no finished pair and no ack, older than the delegate ceiling) are
    # ADVISORY: listed, never refused — blocking would wedge every legal
    # dispatch after any crash.
    timeout_s = state.get("budget", {}).get("timeout_s", DEFAULT_BUDGET["timeout_s"])
    stall_after = max(2 * timeout_s, 3600)
    now = time.time()

    journal_state, journal_view = _journal_view(sroot)
    if journal_state == "files":
        entries = _journal_entries(sroot)      # the file, as it always was
    elif journal_state in ("stale", "unreadable"):
        entries = []
    else:
        entries = list((journal_view or {}).get("tail") or [])
    lifecycle = [e for e in entries
                 if e.get("event") in ("dispatch_open", "dispatch_finished",
                                       "dispatch_heartbeat")]
    last_epoch = None
    for e in lifecycle:
        t = _ts_to_epoch(e.get("at"))
        if t is not None and (last_epoch is None or t > last_epoch):
            last_epoch = t
    if last_epoch is None:
        # Pre-journal state or no dispatches yet: fall back to the state file
        # mtime so an uninitialized-era state still gets a sane reading.
        st_path = _state_path(sroot)
        if st_path.is_file():
            last_epoch = st_path.stat().st_mtime
    seconds_since = (round(now - last_epoch) if last_epoch is not None else None)

    if journal_state == "files":
        open_dispatches = _journal_open(sroot)
    elif journal_state in ("stale", "unreadable"):
        open_dispatches = {}
    elif journal_state in ("ok", "absent"):
        open_dispatches = {row.get("dispatch_id"): row
                           for row in (journal_view or {}).get("open") or []}
    else:
        open_dispatches = _journal_open(sroot)
    # #108: the orphan ceiling is the derived runner breaker — the same
    # derivation the dispatch path enforces, never a re-derived literal.
    ceiling = _timeout_stack().runner_breaker_s(timeout_s)
    orphans = sorted(
        did for did, e in open_dispatches.items()
        if (started := _ts_to_epoch(e.get("at"))) is not None
        and now - started > ceiling
    )

    progress, progress_degraded = _payload_progress(sroot, open_dispatches)

    last_receipt = None
    task_id = state.get("task_id")
    receipt_path = _receipt_path(sroot, task_id) if task_id else None
    if receipt_path is not None and Path(receipt_path).is_file():
        try:
            last_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            last_receipt = None

    out = {
        "task_id": state.get("task_id"),
        "lane": state.get("lane"),
        "accepted": state.get("accepted", False),
        "dispatch_count": len(state.get("dispatches", [])),
        "failure_count": len(state.get("failures", [])),
        "reinit_count": state.get("reinit_count", 0),
        "last_dispatch": (state.get("dispatches") or [{}])[-1].get("at"),
        # TOOL-035: the last dispatch's kill evidence is visible without
        # opening state.json by hand.
        "last_kill_evidence": (state.get("dispatches") or [{}])[-1].get(
            "kill_evidence"),
        "last_activity_at": (time.strftime("%Y-%m-%dT%H:%M:%S",
                                           time.localtime(last_epoch))
                             if last_epoch is not None else None),
        "seconds_since_last_event": (round(now - last_epoch)
                                     if last_epoch is not None else None),
        "stall_after_seconds": stall_after,
        "stall_suspected": bool(last_epoch and now - last_epoch > stall_after),
        "open_journal_ids": sorted(open_dispatches),
        "orphaned_dispatch_ids": orphans,
        "detached_dispatch_ids": sorted(
            str(d.get("dispatch_id")) for d in state.get("dispatches", [])
            if d.get("detached")),
        "journal_tail_corrupt": bool((journal_view or {}).get("tail_corrupt"))
        if journal_state in ("ok", "absent")
        else _journal_tail_corrupt(sroot),
        "journal_events": (int((journal_view or {}).get("count") or 0)
                           if journal_state in ("ok", "absent")
                           else len(entries)),
        "journal_source": ("control.db" if _journal_store(sroot) is not None
                           else "files"),
        "journal_state": journal_state,
        # C3 (#73): a zero-dispatch or nondiscriminating green must be visible
        # without opening the receipt file by hand.
        "last_receipt": {
            "passed": (last_receipt or {}).get("passed"),
            "dispatch_seq": (last_receipt or {}).get("dispatch_seq"),
            "verifier_nondiscriminating":
                (last_receipt or {}).get("verifier_nondiscriminating"),
        },
        # Back-compat: status used to dump the raw state; tests and leaders
        # read those keys directly, so keep them at top level.
        # #105/#109: payload-emitted progress for open dispatches. Monitor
        # path: degradation is reported, never refused on, never killed on.
        "payload_progress": progress,
        "measurement_degraded": progress_degraded,
        "degraded_components": (["payload_progress"]
                                if progress_degraded else []),
        **state,
    }
    # R9: a board nobody can read is a named refusal (the JSON states it), so
    # a reader cannot mistake an empty listing for an empty open set
    return _emit(out, 1 if journal_state in ("stale", "unreadable") else 0)


_ASSIGNMENT = None


def _assignment():
    """core/assignment.py — PLN-4's assignment, verified in the managed mode.

    Same dual-layout resolution as `_task_schema`: the checkout
    (`harnesses/kimi-code/runner/` -> `<repo>/core/`) and the flat install (a
    sibling file). A missing module is a broken install and refuses.
    """
    global _ASSIGNMENT
    if _ASSIGNMENT is None:
        import importlib.util
        here = Path(__file__).resolve().parent
        candidates = [here / "assignment.py"]
        if len(here.parents) > 2:
            candidates.append(here.parents[2] / "core" / "assignment.py")
        for cand in candidates:
            if cand.is_file():
                spec = importlib.util.spec_from_file_location("assignment",
                                                              str(cand))
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _ASSIGNMENT = mod
                break
        else:
            raise SystemExit(_emit({"error": "assignment_module_missing"}, 4))
    return _ASSIGNMENT


def cmd_verify_assignment(args):
    """PLN-4: verify the text the governor minted.

    Two forms, one rule set. **With `--key-file`** (the governor's own use) the
    signature is checked: `core/assignment.verify`'s every check — the ticket,
    the lane, the run, the plan's locator and digest, the times. **Without a
    key** (the lane's use) the text is compared with the governor's own record of
    it: the newest `assignment_start` event in the ledger, read as the reader
    role, holds the text's sha256, its ticket, lane, run, plan digest, expiry and
    nonce, and every one of them must agree. The lane never holds the signing
    key, and this form reads none.
    """
    module = _assignment()
    try:
        text = Path(args.text_file).read_text(encoding="utf-8-sig")
    except OSError as exc:
        return _emit({"ok": False, "code": "assignment_unreadable",
                      "detail": "%s: %s" % (type(exc).__name__, exc)}, 4)
    now = _assignment_now(args.now)
    if not args.key_file:
        return _verify_assignment_by_ledger(args, text, now)
    try:
        key = Path(args.key_file).read_text(encoding="utf-8-sig").strip()
    except OSError as exc:
        return _emit({"ok": False, "code": "assignment_unreadable",
                      "detail": "%s: %s" % (type(exc).__name__, exc)}, 4)
    field = args.field or module.FIELD
    expected = module.Expected(
        ticket_key=args.ticket, lane=args.lane, run_id=args.run_id,
        plan_locator=args.plan_locator, plan_digest=args.plan_digest,
        now=now, not_before=module.NO_EVENT, minted_nonce=module.NO_EVENT)
    reader = _AssignmentField(text, field)
    try:
        verified = module.verify(reader, expected, key=key, field=field)
    except module.ifc.InterfaceRefused as exc:
        return _emit({"ok": False, "code": exc.code, "call": exc.call,
                      "detail": exc.detail}, 4)
    return _emit({"ok": True, "assignment_id": verified.assignment_id,
                  "ticket_key": verified.ticket_key, "lane": verified.lane,
                  "run_id": verified.run_id, "locator": verified.locator,
                  "digest": verified.digest,
                  "intent_key": verified.intent_key,
                  "expires_at": verified.expires_at})


def _verify_assignment_by_ledger(args, text, now):
    """The keyless form: the ledger's record of the text, compared field by field.

    Read-only (`mode=ro`, so the governor's own writer is left alone): the
    newest `assignment_start` for the ticket names the text by its sha256; a
    text that is not that one, a field that differs, or a record past its expiry
    is refused. A ledger that cannot be read is `assignment_unknown`, never a
    pass.
    """
    import hashlib
    import json
    import sqlite3
    if not args.ledger:
        return _emit({"ok": False, "code": "argument_missing",
                      "detail": "the keyless form reads the ledger: --ledger"}, 4)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % (args.ledger,), uri=True)
        try:
            row = conn.execute(
                "SELECT payload FROM events WHERE entity_type='assignment_start' "
                "AND ticket_key=? ORDER BY seq DESC LIMIT 1",
                (args.ticket,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return _emit({"ok": False, "code": "assignment_unknown",
                      "detail": "the ledger cannot be read: %s: %s"
                                % (type(exc).__name__, exc)}, 4)
    if row is None:
        return _emit({"ok": False, "code": "assignment_unknown",
                      "detail": "no assignment is recorded for %r"
                                % (args.ticket,)}, 4)
    try:
        body = json.loads(row[0] or "{}")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return _emit({"ok": False, "code": "assignment_unknown",
                      "detail": "the recorded assignment is not JSON"}, 4)
    for name, expected in (("text_sha256", digest), ("ticket_key", args.ticket),
                           ("lane", args.lane), ("run_id", args.run_id),
                           ("locator", args.plan_locator),
                           ("digest", args.plan_digest)):
        if str(body.get(name) or "") != str(expected):
            return _emit({"ok": False, "code": "assignment_mismatch",
                          "field": name,
                          "detail": "%s is %r in the record, %r here"
                                    % (name, body.get(name), expected)}, 4)
    expires = _assignment_now(body.get("expires_at")) if body.get(
        "expires_at") else None
    if expires is not None and now > expires:
        return _emit({"ok": False, "code": "assignment_expired",
                      "detail": "the assignment expired at %s"
                                % (body.get("expires_at"),)}, 4)
    return _emit({"ok": True, "assignment_id": body.get("assignment_id"),
                  "ticket_key": body.get("ticket_key"),
                  "lane": body.get("lane"), "run_id": body.get("run_id"),
                  "locator": body.get("locator"),
                  "digest": body.get("digest"),
                  "expires_at": body.get("expires_at"),
                  "verified_by": "ledger"})


def _assignment_now(value):
    """The clock the check reads: a stated time, or this process's own."""
    if value is None:
        import datetime
        return datetime.datetime.now(datetime.timezone.utc).timestamp()
    module = _assignment()
    moment = module.parse_time(value)
    if moment is None:
        raise SystemExit(_emit({"ok": False, "code": "argument_missing",
                                "detail": "--now is a time"}, 4))
    return moment


class _AssignmentField:
    """The field's value as the managed mode holds it: read from the text."""

    def __init__(self, text, field):
        self.text = text
        self.field = field

    def read_field(self, ticket_key, field):
        return _FieldView(self.text)


class _FieldView:
    def __init__(self, value):
        self.value = value
        self.version = ""


def cmd_timeouts(args):
    """#108: the one place every timeout knob is discoverable, and the
    preflight that refuses an inverted stack (exit 1 with named
    violations). After the derivation rule, no task-file input can invert
    the stack; the remaining vectors are constants drift (tripwired in
    load_task) and delegate config (probed here)."""
    task = load_task(args.task)
    stack = _timeout_stack()
    timeout_s = task["budget"]["timeout_s"]
    delegate_py = resolve_delegate(args.delegate)
    try:
        r = subprocess.run([sys.executable, delegate_py,
                            "--print-timeout-knobs"],
                           capture_output=True, text=True, timeout=15)
        knobs = json.loads(r.stdout) if r.stdout.strip() else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        knobs = {"knobs_valid": False, "error": f"knobs probe failed: {e}"}
    grace = knobs.get("default_kill_grace_seconds")
    if isinstance(grace, bool) or not isinstance(grace, (int, float)):
        grace = stack.KILL_GRACE_MAX_S
    violations = stack.validate_stack(stack.stack_layers(timeout_s, grace))
    # A legal config edit must not invert the stack either: also check the
    # worst grace the delegate's own validation permits.
    violations += stack.validate_stack(
        stack.stack_layers(timeout_s, stack.KILL_GRACE_MAX_S))
    if not knobs.get("knobs_valid", False):
        violations.append("delegate_config_invalid: "
                          + str(knobs.get("error", "unknown")))
    # TOOL-035/036 composition: with stall_guard enabled the ladder may add
    # worst_case_added_s past the wall-clock deadline. The +120 breaker alone
    # does not cover the +150 worst case; the guarantee lives in the breaker's
    # termination-REQUEST window (+120 + TERMINATION_REQUEST_WAIT_S), shown
    # here as its own layer (timeout_stack.py docstring, Ruling 2026-09-26).
    sg = knobs.get("stall_guard")
    sg = sg if isinstance(sg, dict) else {}
    sg_added = sg.get("worst_case_added_s")
    if isinstance(sg_added, bool) or not isinstance(sg_added, (int, float)):
        sg_added = 0.0
    layers = stack.stack_layers(timeout_s, grace)
    if sg.get("enabled"):
        layers.insert(2, ("stall_guard_ladder", "ladder",
                          float(timeout_s) + sg_added))
        composed = (float(timeout_s) + sg_added + stack.KILL_GRACE_MAX_S
                    + stack.DELEGATE_OVERHEAD_S)
        window = stack.runner_breaker_s(timeout_s) + TERMINATION_REQUEST_WAIT_S
        if composed + stack.MIN_REPORT_MARGIN_S > window:
            violations.append(
                "stall_guard_stack_exceeds_request_window: worst case "
                f"{composed:.0f}s + {stack.MIN_REPORT_MARGIN_S:.0f}s report "
                f"margin exceeds breaker + request window {window:.0f}s")
    layers.insert(-1, ("runner_request_window", "request_window",
                       stack.runner_breaker_s(timeout_s)
                       + TERMINATION_REQUEST_WAIT_S))
    return _emit({
        "task_id": task["task_id"],
        "budget": task["budget"],
        "layers": [{"layer": n, "kind": k, "seconds": s}
                   for n, k, s in layers],
        "constants": {
            "DELEGATE_OVERHEAD_S": stack.DELEGATE_OVERHEAD_S,
            "KILL_GRACE_MAX_S": stack.KILL_GRACE_MAX_S,
            "MIN_REPORT_MARGIN_S": stack.MIN_REPORT_MARGIN_S,
            "RUNNER_BREAKER_MARGIN_S": stack.RUNNER_BREAKER_MARGIN_S,
            "PILOT_BREAKER_MARGIN_S": stack.PILOT_BREAKER_MARGIN_S,
            "DEFAULT_VERIFY_TIMEOUT_S": stack.DEFAULT_VERIFY_TIMEOUT_S,
        },
        "delegate": delegate_py,
        "delegate_knobs": knobs,
        "stall_guard": sg,
        "coherent": not violations,
        "violations": violations,
    }, 0 if not violations else 1)


def cmd_journal(args):
    """A6 (#73): acknowledge resolved orphaned dispatches so they stop
    re-reporting (alert fatigue is a regression, not a mitigation).
    Accepts multiple --ack <dispatch_id> values; appends one record per id."""
    ws = str(Path(args.workspace).resolve())
    sroot = _state_root(ws, args.state_dir)
    if not args.ack:
        raise SystemExit(_emit({"error": "nothing to acknowledge; "
                                         "pass --ack <dispatch_id>"}, 1))
    acked = []
    for did in args.ack:
        rec = _journal_append(sroot, {"event": "dispatch_ack",
                                      "dispatch_id": did})
        acked.append(rec["journal_seq"])
    return _emit({"acknowledged": args.ack, "journal": str(_journal_path(sroot))})


def main(argv=None):
    parser = argparse.ArgumentParser(prog="runner", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("lane", "init", "dispatch", "verify", "accept", "record", "status"):
        p = sub.add_parser(name)
        if name != "status":
            p.add_argument("--task", required=True)
        if name != "lane":
            p.add_argument("--workspace", required=True)
            p.add_argument("--state-dir", default=None,
                           help="override the external runner-state location "
                                "(default: sibling .runner-state/<ws>-<hash>)")
        if name == "init":
            p.add_argument("--reinit", action="store_true",
                           help="re-baseline an already-initialized workspace: "
                                "re-seals the CURRENT tree and resets the "
                                "dispatch budget (counted on state)")
        if name == "dispatch":
            p.add_argument("--delegate", default=None)
            p.add_argument("--agent-map", default=None)
            # #75 (folded into M1): explicit, counted override for the
            # provider-failure circuit breaker — the refuse-unless-explicit
            # pattern shared with --reinit / --allow-zero-dispatch.
            p.add_argument("--reset-provider-gate", action="store_true",
                           help="reset the provider-failure circuit breaker "
                                "as a reviewed decision (the trip count is "
                                "recorded on state)")
        if name == "record":
            p.add_argument("--wire", nargs="+", default=None,
                           help="one or more wire.jsonl files for usage metering")
            p.add_argument("--pricing", default=None)
        if name == "accept":
            # A3 (#73): the reviewed-decision override for a green receipt
            # produced with zero dispatches; counted on state.
            p.add_argument("--allow-zero-dispatch", action="store_true",
                           help="accept a zero-dispatch nondiscriminating "
                                "green receipt as a reviewed decision "
                                "(counted on state)")
            # T2 (escalation audit 2026-10-29): the same reviewed-decision
            # override for a nondiscriminating green receipt at ANY dispatch
            # count; counted on state.
            p.add_argument("--allow-nondiscriminating", action="store_true",
                           help="accept a nondiscriminating green receipt "
                                "(verifier_nondiscriminating: true) at any "
                                "dispatch_seq as a reviewed decision (counted "
                                "on state)")
            p.add_argument("--allow-detached-payload", action="store_true",
                           help="accept while a detached payload may still be "
                                "running, as a reviewed decision (counted on "
                                "state)")
    # A6 (#73): resolve orphaned opens without re-reporting them forever.
    p = sub.add_parser("journal")
    p.add_argument("--workspace", required=True)
    p.add_argument("--state-dir", default=None)
    p.add_argument("--ack", action="append", default=None,
                   help="acknowledge a resolved dispatch_id so it stops "
                        "re-reporting as orphaned")
    # #108: timeout-stack discovery + inversion preflight.
    p = sub.add_parser("timeouts")
    p.add_argument("--task", required=True)
    p.add_argument("--delegate", default=None)
    # PLN-4: the managed mode verifies the governor's assignment from its text —
    # no tracker call, no tracker credential in this process.
    p = sub.add_parser(
        "verify-assignment",
        help="verify an arguspilot.assignment/v1 text against the run's binding")
    p.add_argument("--text-file", required=True)
    p.add_argument("--key-file", default=None,
                   help="the governor's signing key; without it the text is "
                        "checked against the ledger's own record (a lane holds "
                        "no key)")
    p.add_argument("--ledger", default=None,
                   help="the control store the keyless form reads (read-only)")
    p.add_argument("--ticket", required=True)
    p.add_argument("--lane", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--plan-locator", required=True)
    p.add_argument("--plan-digest", required=True)
    p.add_argument("--field", default=None)
    p.add_argument("--now", default=None)
    args = parser.parse_args(argv)
    if args.cmd == "journal":
        return cmd_journal(args)
    return {
        "lane": cmd_lane, "init": cmd_init, "dispatch": cmd_dispatch,
        "verify": cmd_verify, "accept": cmd_accept, "record": cmd_record,
        "status": cmd_status, "timeouts": cmd_timeouts,
        "verify-assignment": cmd_verify_assignment,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
