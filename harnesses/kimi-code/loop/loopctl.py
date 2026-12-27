#!/usr/bin/env python3
"""loopctl — the deterministic half of the unified session controller loop.

The loop itself is one cron task whose prompt is rendered from
``template.md``. Everything in it that can be decided by a program instead of
by the model's good behaviour lives here, so the answer is the same on every
fire and the prompt only has to *report* it:

    bind              validate a spec, render the prompt, write installed.json,
                      print the exact CronCreate arguments
    verify            drift check (ACCIDENT DETECTION ONLY) against installed.json
    job0              run the wirewatch evaluator over this session's wires and
                      emit the single verdict line; exit 1 on stop-severity
    advancement       `advancement_allowed` as a CLI: may this fire spawn a worker?
    clear             owner-issued, counted clear of a delivered finding key
    notify            SessionHeartbeat hook entrypoint: toast + owner inbox
    status            read-only snapshot of the loop state dir

Fail-closed rules, and why they are here rather than in the prompt:

  - UNKNOWN/stale Job 0 suppresses advancement. Job 0 goes detached for large
    wire sets; without this rule the fire would read *last* fire's summary and
    spawn a worker while an escalation evaluation was still in flight.
  - unresolved stop-severity findings suppress advancement until the owner runs
    ``clear``. Nothing the worker writes can clear its own escalation.
  - the drift check catches a template edited after bind. It is labelled
    accident-detection everywhere because the live cron prompt cannot be read
    back (CronList truncates it) and both sides of the comparison are
    agent-writable.

The toast in ``notify`` is best-effort and untested on this host; the durable
guarantee is the on-disk record (``escalations.jsonl``, ``delivered.jsonl``,
``owner-inbox.jsonl``) plus re-delivery on the next fire.

TOOL-014: loop state lives outside every proctored workspace, and the wirewatch
output dir is validated by ``evaluator.check_out_dir`` on every Job 0.

TWO MODES, ONE STORE EACH (S2-P12). The tools below keep their state in files
and are in daily use on machines without a store. A loop root with a
``control.db`` uses only that: every write is a request in ``<root>/spool/``
that ``loopctl tick`` applies in one unit with its ledger event, every read is
``<root>/snapshot.json``, and no file is written next to it or read as a
fallback. A root without one works exactly as it always did, and ``status``
says which mode it read. The crossing is ``loopctl import``, once.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
ROOT = _HERE.parents[2]
for _path in (_HERE, ROOT / "core", ROOT / "scripts",
              ROOT / "harnesses" / "kimi-code" / "wirewatch"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import evaluator  # noqa: E402
import loop_spec  # noqa: E402
import wire_triggers  # noqa: E402

# ── state dir layout ────────────────────────────────────────────────────
INSTALLED = "installed.json"
DELIVERED = "delivered.jsonl"
INBOX = "owner-inbox.jsonl"
LOCK = "lock.json"
JOB0_DIR = "job0"
JOB0_RUN = "job0/last_run.json"
WIREWATCH_DIR = "wirewatch"
ESCALATIONS = "wirewatch/escalations.jsonl"
SUMMARY = "wirewatch/summary.json"

DEFAULT_SESSIONS_ROOT = Path.home() / ".kimi-code" / "sessions"
NOTIFY_REPEAT_MINUTES = 30
JOB0_INLINE_SECONDS = 30
DEFAULT_JOB0_MAX_AGE_MS = 600_000
MODE_FILES = "files"
MODE_CONTROL = "control.db"
IMPORT_SUFFIX = ".imported"

EXIT_BY_OUTCOME = {"NOMINAL": 0, "ESCALATED": 1, "UNKNOWN": 3, "LOCKED": 4,
                   "DRIFT": 5}
EXIT_USAGE = 2
EXIT_PENDING = 3


# ── roots and modes ─────────────────────────────────────────────────────
def _paths_module():
    """core/paths.py — the one source of the roots (STO-1), beside the hook."""
    try:
        import paths  # noqa: F401  (the repo's core/ or the flat install)
    except ImportError:
        return None
    return paths


def default_state_root():
    """The loop root: the owner's override first, then paths.py, never a literal.

    `MODEL_PROCTOR_LOOP_ROOT` keeps the meaning it always had; without it the
    root is the `loop_state` root `core/paths.py` resolves (BVH_PATH_LOOP_STATE
    moves it, and the fixed default lives in exactly one place).
    """
    override = os.environ.get("MODEL_PROCTOR_LOOP_ROOT")
    if override:
        return Path(override).expanduser()
    paths = _paths_module()
    if paths is None:
        raise SystemExit(json.dumps(
            {"error": "paths_unavailable",
             "detail": "core/paths.py is the source of the loop root and it "
                       "cannot be imported; set MODEL_PROCTOR_LOOP_ROOT"},
            sort_keys=True))
    return Path(paths.get("loop_state")).expanduser()


def loop_root(state_dir=None, root=None):
    """The root a call works in: named, else the state dir's parent.

    State dirs are the root's children (`bindings()` walks them), so a call
    about one state dir never depends on the ambient environment.
    """
    if root:
        return Path(root).expanduser()
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve().parent
    return default_state_root()


def store_for(state_dir=None, root=None, control_db=None):
    client = _loop_state()
    return client.store_for(loop_root(state_dir, root), control_db=control_db)


def commands_for(store, *, actor=None):
    """StateCommands with the loop's handlers: the one writer, nothing of ours.

    Until S7a's governor runs it, `loopctl tick` is the caller; the governor's
    own tick will construct the same object with the same handlers.
    """
    client = _loop_state()
    handlers = client.LoopHandlers()
    state_commands = _state_commands()
    try:
        return state_commands.StateCommands(
            store.db, store.spool, store.state_root,
            handlers=handlers.mapping(),
            snapshot_parts={"loop": handlers.snapshot_part})
    except Exception as exc:
        raise SystemExit(json.dumps(
            {"error": "store_unreadable", "store": str(store.db),
             "detail": f"{type(exc).__name__}: {exc}"}, sort_keys=True))


def _state_commands():
    try:
        import state_commands
    except ImportError as exc:
        raise SystemExit(json.dumps(
            {"error": "state_commands_unavailable",
             "detail": f"{type(exc).__name__}: {exc}"}, sort_keys=True))
    return state_commands


def loop_id_of(state_dir):
    return str(Path(state_dir).expanduser().resolve())


def _loop_state():
    """core/loop_state.py, imported when a call needs the store (never at start).

    The gate imports this module on every spawn; the governor half of the store
    (the ledger) is not installed beside a flat loop folder, so nothing here may
    be needed to answer when the root is in files mode.
    """
    try:
        import loop_state
    except ImportError as exc:
        raise SystemExit(json.dumps(
            {"error": "loop_state_unavailable",
             "detail": f"{type(exc).__name__}: {exc}; the store mode needs "
                       f"core/loop_state.py beside this file"}, sort_keys=True))
    return loop_state


def _check_path(target, root, op="write"):
    """paths.resolve(), with the loop root as the table: one write-path source."""
    paths = _paths_module()
    if paths is None:
        raise SystemExit(json.dumps(
            {"error": "paths_unavailable", "target": str(target)}, sort_keys=True))
    table = dict(paths.roots())
    table["loop_state"] = Path(root)
    try:
        return paths.resolve(op, Path(target), role=paths.ROLE_OWNER,
                             roots_table=table)
    except paths.PathRefused as exc:
        raise SystemExit(json.dumps(
            {"error": "path_refused", "reason": exc.reason,
             "target": exc.target}, sort_keys=True))


def _store_result(result, mode):
    """The answer a store-mode call returns: applied, refused or pending."""
    result = dict(result or {})
    result["mode"] = mode
    result.setdefault("state", "applied")
    result["applied"] = result.get("state") == "applied"
    return result


# ── small deterministic helpers ─────────────────────────────────────────
def now_ms():
    return int(time.time() * 1000)


def finding_key(finding):
    """Identity key: (trigger, wire, evidence fingerprint).

    Deterministic and stable across runs — the same finding delivered twice
    hashes the same, which is what makes dedupe and owner-clear possible.
    """
    payload = json.dumps(
        {"trigger": finding.get("trigger"), "wire": finding.get("wire"),
         "evidence": finding.get("evidence") or {}},
        sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def read_jsonl(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def append_jsonl(path, record):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")


def verdict_line(job, outcome, **fields):
    """One machine-parseable line, field order fixed by the caller.

    ``LOOP:v1 JOB0 ESCALATED stops=1 wires=6 key=abcd1234`` — the version header
    is the only version marker a transcript can be read for.
    """
    parts = [f"LOOP:v{loop_spec.TEMPLATE_VERSION}", job.upper(), outcome]
    parts += [f"{key}={value}" for key, value in fields.items()
              if value is not None]
    return " ".join(parts)


# ── installed state ─────────────────────────────────────────────────────
def installed_path(state_dir):
    return Path(state_dir) / INSTALLED


def load_installed(state_dir):
    return read_json(installed_path(state_dir), {}) or {}


def spec_for_state(state_dir, spec_path=None, store=None):
    """Rebuild the spec from a file, else from the binding (file or snapshot)."""
    if spec_path:
        return loop_spec.load_spec(spec_path)
    stored = None
    if store is not None and store.mode == MODE_CONTROL:
        entry = _snapshot_loop(_loop_state().LoopClient(store),
                               loop_id_of(state_dir))
        stored = entry.get("spec") if entry else None
    else:
        installed = load_installed(state_dir)
        stored = installed.get("spec")
    if not stored:
        raise SystemExit(json.dumps(
            {"error": "no_installed_spec",
             "detail": ("state dir has no installed.json with a spec; run "
                        "`loopctl bind --spec <file>` first")
                       if store is None or store.mode != MODE_CONTROL else
                       ("no binding with a spec: run `loopctl bind --spec "
                        "<file>` first"),
             "state_dir": str(state_dir)}, sort_keys=True))
    return loop_spec.load_spec_dict(stored)


def spec_sha256(spec):
    blob = json.dumps(spec.to_json(), sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def template_sha256(path):
    text = Path(path).read_text("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    if not text.endswith("\n"):
        text += "\n"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── bind / verify ───────────────────────────────────────────────────────
def bind(spec, workspace=None, bound_at=None, *, state_root=None,
         control_db=None, spec_path=None, wait_seconds=None):
    """Validate, render, record. Never creates the cron: only the agent can."""
    spec = loop_spec.whole(spec)         # 180.0 is 180, stored as int (C3)
    problems = loop_spec.validate_spec(spec, workspace=workspace)
    if problems:
        raise SystemExit(json.dumps(
            {"error": "spec_invalid", "problems": problems,
             "session_id": spec.session_id}, indent=2, sort_keys=True))

    prompt = loop_spec.render_prompt(spec)
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    state = Path(spec.state_dir).expanduser()
    store = store_for(state, state_root, control_db)
    if store.mode == MODE_CONTROL:
        return _bind_store(spec, state, store, workspace=workspace,
                           bound_at=bound_at, prompt=prompt, digest=digest,
                           spec_path=spec_path, wait_seconds=wait_seconds)
    _check_path(state / INSTALLED, state_root or loop_root(state))
    state.mkdir(parents=True, exist_ok=True)

    installed = {
        "version": loop_spec.TEMPLATE_VERSION,
        "header": loop_spec.HEADER,
        "session_id": spec.session_id,
        "workspace": str(Path(workspace).resolve()) if workspace else None,
        "state_dir": str(state.resolve()),
        "cron_expr": spec.cron_expr,
        "cadence_minutes": spec.cadence_minutes,
        "fire_budget_s": spec.fire_budget_s,
        "job0_max_age_ms": spec.job0_max_age_ms,
        "prompt_sha256": digest,
        "template_sha256": template_sha256(spec.template_path),
        "spec_sha256": spec_sha256(spec),
        "prompt_bytes": len(prompt.encode("utf-8")),
        "prompt_lines": prompt.count("\n"),
        "jobs": [job.as_dict() for job in spec.jobs],
        "outcomes": list(loop_spec.OUTCOMES),
        "drift_guard_scope": loop_spec.DRIFT_GUARD_SCOPE,
        "toast_delivery": loop_spec.TOAST_DELIVERY,
        "bound_at": bound_at if bound_at is not None else now_ms(),
        "spec": spec.to_json(),
    }
    write_json(installed_path(state), installed)
    return {
        "installed": str(installed_path(state).resolve()),
        "prompt_sha256": digest,
        "prompt_lines": installed["prompt_lines"],
        "prompt_bytes": installed["prompt_bytes"],
        "cron_arguments": loop_spec.cron_arguments(spec),
        "drift_guard_scope": loop_spec.DRIFT_GUARD_SCOPE,
        "next": "create exactly one cron with cron_arguments verbatim "
                "(delete the old slot in the same step when replacing)",
    }


def _bind_document(spec, state, workspace, bound_at, prompt, digest):
    return {
        "version": loop_spec.TEMPLATE_VERSION,
        "header": loop_spec.HEADER,
        "session_id": spec.session_id,
        "workspace": str(Path(workspace).resolve()) if workspace else None,
        "state_dir": str(state.resolve()),
        "cron_expr": spec.cron_expr,
        "cadence_minutes": spec.cadence_minutes,
        "fire_budget_s": spec.fire_budget_s,
        "job0_max_age_ms": spec.job0_max_age_ms,
        "prompt_sha256": digest,
        "template_sha256": template_sha256(spec.template_path),
        "spec_sha256": spec_sha256(spec),
        "prompt_bytes": len(prompt.encode("utf-8")),
        "prompt_lines": prompt.count("\n"),
        "jobs": [job.as_dict() for job in spec.jobs],
        "outcomes": list(loop_spec.OUTCOMES),
        "drift_guard_scope": loop_spec.DRIFT_GUARD_SCOPE,
        "toast_delivery": loop_spec.TOAST_DELIVERY,
        "bound_at": bound_at if bound_at is not None else now_ms(),
        "spec": spec.to_json(),
    }


def _bind_store(spec, state, store, *, workspace, bound_at, prompt, digest,
                spec_path=None, wait_seconds=None):
    """The same document, submitted: the store is the record, no file is made."""
    client = _loop_state().LoopClient(store, **(
        {"wait_seconds": wait_seconds} if wait_seconds is not None else {}))
    loop_id = loop_id_of(state)
    entry = _snapshot_loop(client, loop_id)
    expected = int(entry.get("revision") or 0) if entry else 0
    document = _bind_document(spec, state, workspace, bound_at, prompt, digest)
    result = client.submit("loop_bind", {
        "loop_id": loop_id, "installed": document, "spec_path": spec_path,
        "expected_revision": expected, "actor_role": "owner"})
    answer = result.get("payload") or {}
    out = {
        "installed": (f"{store.db}#loop_state/{loop_id}"
                      if result.get("state") == "applied" else None),
        "prompt_sha256": digest,
        "prompt_lines": document["prompt_lines"],
        "prompt_bytes": document["prompt_bytes"],
        "cron_arguments": loop_spec.cron_arguments(spec),
        "drift_guard_scope": loop_spec.DRIFT_GUARD_SCOPE,
        "next": "create exactly one cron with cron_arguments verbatim "
                "(delete the old slot in the same step when replacing)",
        "revision": answer.get("revision", result.get("revision")),
        "request": result.get("request"),
        "governor": ("ticking" if result.get("state") != "pending" else
                     "not answering (the request stays in the spool)"),
    }
    if result.get("state") == "refused":
        out["refusal"] = result.get("code")
        out["detail"] = (result.get("payload") or {}).get("detail")
    out.update({"state": result.get("state"), "detail": result.get("detail")})
    return _store_result(out, store.mode)


def _snapshot_loop(client, loop_id, session_id=None):
    """The snapshot's entry for one loop or session, matched without a store read."""
    loops = client.loops() or {}
    wanted = os.path.normcase(loop_id)
    for key, entry in loops.items():
        if os.path.normcase(str(key)) == wanted:
            return entry
    if session_id:
        for entry in loops.values():
            if entry.get("session_id") == session_id:
                return entry
    return None


def drift_check(state_dir, spec, *, state_root=None, control_db=None):
    """(outcome, detail) for the Job-4 accident check.

    ACCIDENT DETECTION ONLY. A pass means the template on disk still renders to
    the prompt recorded at bind. It does not mean the live cron prompt is that
    prompt: CronList truncates it, and the binding is agent-writable (the file in
    files mode, the store's row behind the same login in control mode).
    """
    store = store_for(state_dir, state_root, control_db)
    if store.mode == MODE_CONTROL:
        return _drift_store(store, state_dir, spec)
    installed = load_installed(state_dir)
    if not installed.get("prompt_sha256"):
        return "UNKNOWN", "never_bound"
    return _compare_drift(installed, spec)


def _compare_drift(installed, spec):
    try:
        rendered = hashlib.sha256(
            loop_spec.render_prompt(spec).encode("utf-8")).hexdigest()
        template = template_sha256(spec.template_path)
    except (OSError, ValueError) as exc:
        return "UNKNOWN", f"render_failed:{type(exc).__name__}"
    if rendered != installed.get("prompt_sha256"):
        return "DRIFT", "prompt_sha256_mismatch"
    if template != installed.get("template_sha256"):
        return "DRIFT", "template_sha256_mismatch"
    if installed.get("version") != loop_spec.TEMPLATE_VERSION:
        return "DRIFT", f"template_version:{installed.get('version')}"
    return "NOMINAL", "ok"


def _drift_store(store, state_dir, spec):
    """The same comparison, on the row the snapshot publishes — or UNKNOWN."""
    client = _loop_state().LoopClient(store)
    snapshot = client.snapshot()
    if snapshot.reason in _UNREADABLE_SNAPSHOT or snapshot.stale:
        return "UNKNOWN", f"snapshot_{snapshot.reason or 'stale'}"
    entry = _snapshot_loop(client, loop_id_of(state_dir))
    if entry is None:
        return "UNKNOWN", "never_bound"
    if not entry.get("prompt_sha256"):
        return "UNKNOWN", "never_bound"
    return _compare_drift(entry, spec)


_UNREADABLE_SNAPSHOT = ("snapshot_missing", "snapshot_unreadable",
                        "snapshot_no_payload", "snapshot_future")


# ── Job 0 ───────────────────────────────────────────────────────────────
def resolve_wires(spec, sessions_root=None, session_id=None):
    root = Path(sessions_root or spec.kimi_sessions_root
                or DEFAULT_SESSIONS_ROOT).expanduser()
    session = session_id or spec.session_id
    patterns = [glob.replace("{session_id}", session)
                for glob in spec.wire_globs]
    found = set()
    for pattern in patterns:
        found.update(str(p) for p in root.glob(pattern) if Path(p).is_file())
    return sorted(found)


def acquire_lock(state_dir, ttl_ms, at=None):
    """(acquired, holder). Age-only, so the answer is the same on every host."""
    at = at if at is not None else now_ms()
    path = Path(state_dir) / LOCK
    holder = read_json(path, {})
    if holder:
        age = at - int(holder.get("acquired_at") or 0)
        if 0 <= age <= ttl_ms + 120_000:
            return False, holder
    write_json(path, {"pid": os.getpid(), "acquired_at": at, "ttl_ms": ttl_ms})
    return True, None


def release_lock(state_dir):
    path = Path(state_dir) / LOCK
    try:
        if read_json(path, {}).get("pid") == os.getpid():
            path.unlink()
    except OSError:
        pass


def record_delivery(state_dir, findings, at=None):
    """Mark escalation keys seen. Delivery/dedupe state, never a workspace write."""
    at = at if at is not None else now_ms()
    seen = {row.get("key") for row in read_jsonl(Path(state_dir) / DELIVERED)
            if row.get("kind") == "pending"}
    new = 0
    for finding in findings:
        if finding.get("severity") not in evaluator.ESCALATION_SEVERITIES:
            continue
        key = finding_key(finding)
        if key in seen:
            continue
        new += 1
        append_jsonl(Path(state_dir) / DELIVERED,
                     {"kind": "pending", "key": key, "first_seen": at,
                      "trigger": finding.get("trigger"),
                      "severity": finding.get("severity"),
                      "wire": finding.get("wire")})
    return new


def job0(state_dir, spec=None, wires=None, journal=None, cwd_boundary=None,
         at=None, session_id=None, sessions_root=None, *, state_root=None,
         control_db=None, wait_seconds=None):
    """Evaluate this session's wires. Returns a result dict; never raises for
    a measurement outcome (a missing evaluator is a usage error, not UNKNOWN).
    """
    at = at if at is not None else now_ms()
    state = Path(state_dir).expanduser()
    store = store_for(state, state_root, control_db)
    recorder = _Recorder(store, state, wait_seconds=wait_seconds)
    spec = spec or spec_for_state(state, store=store)
    wire_paths = list(wires or [])
    if not wire_paths:
        wire_paths = resolve_wires(spec, sessions_root=sessions_root,
                                   session_id=session_id)
    if not wire_paths:
        return _job0_result(state, "UNKNOWN", "no_wires", at, {},
                            recorder=recorder)

    total_bytes = sum(Path(p).stat().st_size for p in wire_paths
                      if Path(p).is_file())
    if (total_bytes > spec.job0_inline_max_bytes
            or len(wire_paths) > spec.job0_inline_max_wires):
        result = _job0_result(
            state, "UNKNOWN", "job0_detached_required", at,
            {"wires": len(wire_paths), "bytes": total_bytes},
            recorder=recorder)
        result["detach_command"] = _detach_command(state, spec, wire_paths,
                                                   journal)
        return result

    acquired, holder = acquire_lock(state, ttl_ms=2 * spec.fire_budget_s * 1000,
                                    at=at)
    if not acquired:
        return _job0_result(state, "LOCKED", "held", at,
                            {"holder_pid": holder.get("pid")}, recorder=recorder)
    try:
        out = state / WIREWATCH_DIR
        try:
            evaluator.check_out_dir(out, wire_paths, cwd=cwd_boundary)
        except SystemExit as exc:
            return _job0_result(state, "UNKNOWN", "out_dir_refused", at,
                                {"detail": str(exc.code)}, recorder=recorder)
        try:
            findings, per_wire = evaluator.evaluate_paths(wire_paths,
                                                          journal_path=journal)
            summary = evaluator.write_outputs(out, findings, per_wire,
                                             journal_path=journal)
        except Exception as exc:  # a broken measurement is named, never clear
            return _job0_result(state, "UNKNOWN",
                                f"evaluator_error:{type(exc).__name__}", at,
                                {"detail": str(exc)[:200]}, recorder=recorder)
        stops = [finding_key(f) for f in findings
                 if f.get("severity") == "stop"]
        escalations = [f for f in findings
                       if f.get("severity") in evaluator.ESCALATION_SEVERITIES]
        delivered = [{"key": finding_key(f), "trigger": f.get("trigger"),
                      "severity": f.get("severity"), "wire": f.get("wire")}
                     for f in escalations]
        new = recorder.deliver(delivered, at)
        outcome = "ESCALATED" if summary["stops"] else "NOMINAL"
        result = _job0_result(state, outcome, None, at, {
            "stops": summary["stops"],
            "lane_switch": summary["by_severity"].get("lane_switch", 0),
            "flag": summary["by_severity"].get("flag", 0),
            "wires": len(wire_paths),
            "unmeasurable": ",".join(sorted({u["trigger"] for u in
                                             summary["unmeasurable"]})) or "-",
            "new": new,
            "key": (stops[0] if stops else
                    (finding_key(escalations[0]) if escalations else "-")),
        }, recorder=recorder)
        run = {
            "finished_at": at,
            "session_id": spec.session_id,
            "verdict": outcome,
            "reason": None,
            "stops": summary["stops"],
            "stop_keys": stops,
            "findings": summary["findings"],
            "wires": [str(Path(p).name) for p in wire_paths],
            "wire_bytes": total_bytes,
            "journal": str(journal) if journal else None,
            "summary_sha256": _sha256_file(out / "summary.json"),
            "job0_max_age_ms": spec.job0_max_age_ms,
        }
        recorded = recorder.run(run, delivered)
        result["stop_keys"] = stops
        if recorded:
            result["recorded"] = recorded.get("state", "applied")
        for key in ("mode", "state", "applied", "request", "revision",
                    "detail", "new"):
            if recorded.get(key) is not None:
                result[key] = recorded[key]
        return result
    finally:
        release_lock(state)


def _job0_result(state, outcome, reason, at, fields, recorder=None):
    ordered = {}
    if reason:
        ordered["reason"] = reason
    for key in ("stops", "lane_switch", "flag", "wires", "unmeasurable",
                "new", "key"):
        if key in fields:
            ordered[key] = fields[key]
    line = verdict_line("JOB0", outcome, **ordered)
    result = {"outcome": outcome, "reason": reason, "line": line,
              "exit_code": EXIT_BY_OUTCOME[outcome], "state_dir": str(state),
              "at": at}
    result.update(fields)
    if outcome in ("UNKNOWN", "LOCKED"):
        record = {"finished_at": at, "verdict": outcome, "reason": reason,
                  "stops": 0, "stop_keys": [], "findings": 0}
        if recorder is None:
            write_json(Path(state) / JOB0_RUN, record)
        else:
            recorded = recorder.run(record, [])
            for key in ("mode", "state", "applied", "request", "detail"):
                if recorded.get(key) is not None:
                    result[key] = recorded[key]
    return result


def _detach_command(state, spec, wires, journal):
    parts = [sys.executable, str(Path(__file__).resolve()), "job0",
             "--state-dir", str(state)]
    for wire in wires:
        parts += ["--wire", str(wire)]
    if journal:
        parts += ["--journal", str(journal)]
    return parts


class _Recorder:
    """Where one tick's record goes: the files, or a request with its answer.

    Files mode writes `job0/last_run.json` and `delivered.jsonl` exactly as it
    always did. Control mode submits the run and the delivered keys as one
    `loop_job0` request: the store is the record, no file is written, and the
    answer names whether it was applied, refused, or is still in the spool.
    """

    def __init__(self, store, state_dir, *, wait_seconds=None):
        self.store = store
        self.state_dir = Path(state_dir)
        self.wait_seconds = wait_seconds
        self._client_made = None

    @property
    def control(self):
        return self.store.mode == MODE_CONTROL

    def _client(self):
        if self._client_made is None:
            extra = ({"wait_seconds": self.wait_seconds}
                     if self.wait_seconds is not None else {})
            self._client_made = _loop_state().LoopClient(self.store, **extra)
        return self._client_made

    def deliver(self, findings, at):
        if not self.control:
            return record_delivery(self.state_dir, findings, at=at)
        return None          # the store decides which keys are new (the answer)

    def run(self, run, delivered):
        if not self.control:
            _check_path(self.state_dir / JOB0_RUN,
                        self.state_dir.parent)
            write_json(self.state_dir / JOB0_RUN, run)
            return {}
        entry = _snapshot_loop(self._client(), loop_id_of(self.state_dir))
        expected = int(entry.get("revision") or 0) if entry else 0
        result = self._client().submit("loop_job0", {
            "loop_id": loop_id_of(self.state_dir), "run": run,
            "deliver": list(delivered or []), "actor_role": "owner"})
        answer = result.get("payload") or {}
        out = _store_result(result, self.store.mode)
        if answer.get("revision") is not None:
            out["revision"] = answer["revision"]
        if answer.get("new") is not None:
            out["new"] = answer["new"]
        return out


def _sha256_file(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


# ── advancement suppression ─────────────────────────────────────────────
def cleared_keys(state_dir):
    cleared = {}
    for row in read_jsonl(Path(state_dir) / DELIVERED):
        if row.get("kind") == "clear":
            cleared[row.get("key")] = row
    return cleared


def stop_keys(state_dir):
    """Stop-severity keys this fire's Job 0 produced, else the last output."""
    run = read_json(Path(state_dir) / JOB0_RUN, {}) or {}
    if "stop_keys" in run:
        return list(run["stop_keys"])
    keys = []
    for row in read_jsonl(Path(state_dir) / ESCALATIONS):
        if row.get("severity") == "stop":
            keys.append(row.get("key") or finding_key(row))
    return keys


def files_decision(state_dir, at=None):
    """(allowed, reason) for one files-mode dir — the base, unchanged.

    This is base commit 7daa02e's `advancement_allowed` body, moved here rather
    than re-written: the same files, the same words, and the same leniency (a
    cut line in `delivered.jsonl` is skipped; a `last_run.json` that does not
    parse reads as `job0_never_ran`). `loop_state.gate` calls this and keeps no
    second copy, so files mode answers exactly as it always did.
    """
    at = at if at is not None else now_ms()
    state = Path(state_dir)
    installed = load_installed(state)
    max_age = int(installed.get("job0_max_age_ms") or DEFAULT_JOB0_MAX_AGE_MS)
    run = read_json(state / JOB0_RUN, {}) or {}
    if not run:
        return False, "job0_never_ran"
    finished = run.get("finished_at")
    if not isinstance(finished, (int, float)) or isinstance(finished, bool):
        return False, "job0_unreadable:no_finished_at"
    age = at - finished
    if age > max_age:
        return False, f"job0_stale:age={age}ms>max={max_age}ms"
    verdict = run.get("verdict")
    if verdict in ("UNKNOWN", "LOCKED", "DRIFT"):
        return False, f"job0_{verdict.lower()}:{run.get('reason') or 'no_reason'}"
    cleared = set(cleared_keys(state))
    keys = stop_keys(state)
    unresolved = sorted({k for k in keys if k and k not in cleared})
    if unresolved:
        return False, ("stops_unresolved:%d:%s"
                       % (len(unresolved), ",".join(unresolved[:3])))
    resolved = len([k for k in keys if k in cleared])
    return True, ("ok:stops_cleared=%d" % resolved) if resolved else "ok"


def advancement_allowed(state_dir, at=None, *, state_root=None,
                        control_db=None):
    """(allowed, reason) for one state dir.

    Files mode is `files_decision` — the base's own function, including its `at`
    (the loop suite judges a run at a chosen time). Store mode is
    `loop_state.gate`, whose facts are judged at read time.
    """
    root = loop_root(state_dir, state_root)
    try:
        store = _loop_state().store_for(root,
                                        control_db=_named_store(control_db))
    except Exception as exc:           # a refused mode is a block, not a crash
        return False, str(getattr(exc, "detail", None)
                          or getattr(exc, "code", None) or exc)
    if store.mode == MODE_FILES:
        return files_decision(state_dir, at)
    return _loop_state().gate(root=root, state_dir=state_dir,
                              store=_named_store(control_db))


def advancement_for_session(state_root=None, session=None, *, control_db=None):
    """(allowed, reason) for one session over a root — `loop_state.gate`."""
    return _loop_state().gate(
        root=Path(state_root).expanduser() if state_root else None,
        session=session, store=_named_store(control_db))


def _named_store(control_db):
    """`--control-db` names a store outright; it never switches a files root."""
    return Path(control_db).expanduser() if control_db else None


def clear_key(state_dir, key, reason, at=None, by="owner", *, state_root=None,
              control_db=None, wait_seconds=None):
    """Counted, owner-issued clear. Refuses a key it has never seen.

    The owner's, in both modes: in control.db mode the request carries
    `actor_role: owner` and the store refuses anyone else.
    """
    at = at if at is not None else now_ms()
    state = Path(state_dir)
    store = store_for(state, state_root, control_db)
    if store.mode == MODE_CONTROL:
        return _clear_store(store, state, key, reason, at, by,
                            wait_seconds=wait_seconds)
    _check_path(state / DELIVERED, state.parent)
    known = {row.get("key") for row in read_jsonl(state / DELIVERED)
             if row.get("kind") == "pending"}
    known.update(stop_keys(state))
    if key not in known:
        return {"cleared": False,
                "detail": "key is not a delivered or pending finding; a clear "
                          "must name something that was actually delivered"}
    prior = [row for row in read_jsonl(state / DELIVERED)
             if row.get("kind") == "clear" and row.get("key") == key]
    record = {"kind": "clear", "key": key, "cleared_at": at, "by": by,
              "reason": reason, "clear_count": len(prior) + 1}
    append_jsonl(state / DELIVERED, record)
    return {"cleared": True, "record": record}


def _clear_store(store, state_dir, key, reason, at, by, *, wait_seconds=None):
    client = _loop_state().LoopClient(store, **(
        {"wait_seconds": wait_seconds} if wait_seconds is not None else {}))
    entry = _snapshot_loop(client, loop_id_of(state_dir))
    expected = int(entry.get("revision") or 0) if entry else 0
    result = client.submit("loop_clear", {
        "loop_id": loop_id_of(state_dir), "key": key, "reason": reason,
        "at": at, "expected_revision": expected, "actor_role": by},
        timeout=wait_seconds)
    answer = dict(result.get("payload") or {})
    out = {"cleared": bool(answer.get("cleared")),
           "record": {"kind": "clear", "key": key, "cleared_at": at, "by": by,
                      "reason": reason,
                      "clear_count": answer.get("clear_count")},
           "mode": store.mode, "state": result.get("state"),
           "request": result.get("request")}
    if answer.get("detail"):
        out["detail"] = answer["detail"]
        out["record"] = None
    elif result.get("detail") and result.get("state") == "pending":
        out["detail"] = result["detail"]
        out["record"] = None
    if result.get("state") == "refused":
        out["cleared"] = False
        out["record"] = None
        out["detail"] = result.get("code")
    return out


# ── notify: the SessionHeartbeat hook entrypoint ────────────────────────
def bindings(state_root=None, *, control_db=None):
    """(state dir, binding) for every bound loop, from the files or the store."""
    root = Path(state_root).expanduser() if state_root else default_state_root()
    store = _loop_state().store_for(root, control_db=control_db)
    if store.mode == MODE_CONTROL:
        out = []
        for entry in _loop_state().LoopClient(store).loops().values():
            if entry.get("session_id"):
                out.append((Path(entry.get("state_dir") or entry["loop_id"]),
                            entry))
        return out
    if not root.is_dir():
        return []
    out = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        installed = read_json(child / INSTALLED)
        if isinstance(installed, dict) and installed.get("session_id"):
            out.append((child, installed))
    return out


def matching_state_dirs(payload, state_root=None, state_dir=None,
                        *, control_db=None):
    if state_dir:
        return [Path(state_dir)]
    session = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or "")
    matched = []
    for path, installed in bindings(state_root, control_db=control_db):
        if session and installed.get("session_id") == session:
            matched.append(path)
            continue
        if not session and cwd and installed.get("workspace"):
            if Path(cwd).resolve() == Path(installed["workspace"]).resolve():
                matched.append(path)
    return matched


_TOAST_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$texts = $template.GetElementsByTagName('text')
$texts.Item(0).AppendChild($template.CreateTextNode($env:MP_TOAST_TITLE)) > $null
$texts.Item(1).AppendChild($template.CreateTextNode($env:MP_TOAST_BODY)) > $null
$toast = New-Object Windows.UI.Notifications.ToastNotification $template
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('model_proctor').Show($toast)
"""


def toast_windows(title, body, run=subprocess.run):
    """Best-effort Windows toast, then a msg.exe fallback.

    Zero-tested on this host and fail-open: the caller has already written the
    durable record. ``msg.exe`` is absent on Windows Home and needs a console
    session, so the fallback is a caveat, not a channel.
    """
    env = dict(os.environ, MP_TOAST_TITLE=title[:120], MP_TOAST_BODY=body[:400])
    try:
        run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
             _TOAST_SCRIPT], env=env, capture_output=True, text=True,
            timeout=15)
        return "toast"
    except Exception:
        pass
    try:
        run(["msg", "*", f"{title}: {body}"], capture_output=True, text=True,
            timeout=15)
        return "msg"
    except Exception:
        return "none"


def notify(payload, state_root=None, state_dir=None, toast=None,
           at=None, repeat_ms=None, dry_run=False, *, control_db=None,
           wait_seconds=None):
    """Compare stops against the record; toast + inbox on a new one.

    Self-filtering is the first thing it does: a hook is host-global, so a
    payload from a session with no bound loop is a silent no-op.
    """
    at = at if at is not None else now_ms()
    repeat_ms = (repeat_ms if repeat_ms is not None
                 else NOTIFY_REPEAT_MINUTES * 60 * 1000)
    toast = toast or toast_windows
    store = _loop_state().store_for(
        Path(state_root).expanduser() if state_root else default_state_root(),
        control_db=control_db)
    if store.mode == MODE_CONTROL and not state_dir:
        return _notify_store(store, payload, toast, at, repeat_ms, dry_run,
                             wait_seconds=wait_seconds)
    dirs = matching_state_dirs(payload, state_root=state_root,
                               state_dir=state_dir, control_db=control_db)
    if not dirs:
        return {"action": "noop", "reason": "no_binding_for_session",
                "toasted": [], "silent": []}

    toasted, silent = [], []
    for state in dirs:
        state = Path(state)
        cleared = cleared_keys(state)
        last_toast = {}
        for row in read_jsonl(state / DELIVERED):
            if row.get("kind") == "toast" and row.get("key"):
                last_toast[row["key"]] = row.get("at") or 0
        keys = [k for k in dict.fromkeys(stop_keys(state))
                if k and k not in cleared]
        if not keys:
            silent.append({"state_dir": str(state), "reason": "no_uncleared_stop"})
            continue
        for key in keys:
            previous = last_toast.get(key)
            if previous is not None and at - int(previous) < repeat_ms:
                silent.append({"key": key, "reason": "recently_toasted"})
                continue
            title = "model_proctor: stop-severity escalation"
            body = (f"{key} in {state.name} is unresolved. "
                    f"Advancement is suppressed until the owner clears it.")
            channel = "dry-run" if dry_run else toast(title, body)
            append_jsonl(state / INBOX, {
                "kind": "stop", "key": key, "at": at, "channel": channel,
                "session_id": payload.get("session_id"),
                "cwd": payload.get("cwd"), "title": title, "body": body})
            append_jsonl(state / DELIVERED, {"kind": "toast", "key": key,
                                             "at": at, "channel": channel})
            toasted.append({"key": key, "channel": channel})
    action = "toasted" if toasted else "silent"
    return {"action": action, "toasted": toasted, "silent": silent,
            "toast_delivery": loop_spec.TOAST_DELIVERY}


def _notify_store(store, payload, toast, at, repeat_ms, dry_run, *,
                  wait_seconds=None):
    """The same decision from the snapshot; the toast is recorded as a request."""
    session = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or "")
    client = _loop_state().LoopClient(store, **(
        {"wait_seconds": wait_seconds} if wait_seconds is not None else {}))
    snapshot = client.snapshot()
    toasted, silent, requests = [], [], []
    if snapshot.reason in _UNREADABLE_SNAPSHOT or snapshot.stale:
        return {"action": "noop",
                "reason": snapshot.reason or "snapshot_stale",
                "toasted": [], "silent": [],
            "mode": MODE_CONTROL, "toast_delivery": loop_spec.TOAST_DELIVERY}
    entries = list(_loop_state().LoopClient(store).loops().values())
    matched = []
    for entry in entries:
        if session and entry.get("session_id") == session:
            matched.append(entry)
        elif not session and cwd and entry.get("workspace"):
            if Path(cwd).resolve() == Path(entry["workspace"]).resolve():
                matched.append(entry)
    if not matched:
        return {"action": "noop", "reason": "no_binding_for_session",
                "toasted": [], "silent": [], "mode": MODE_CONTROL,
                "toast_delivery": loop_spec.TOAST_DELIVERY}
    for entry in matched:
        keys = [k for k in dict.fromkeys(entry.get("unresolved_stops") or [])
                if k]
        if not keys:
            silent.append({"loop_id": entry.get("loop_id"),
                           "reason": "no_uncleared_stop"})
            continue
        toasts = entry.get("toasts") or {}
        fresh = []
        for key in keys:
            previous = toasts.get(key)
            if previous is not None and at - int(previous) < repeat_ms:
                silent.append({"key": key, "reason": "recently_toasted"})
                continue
            fresh.append(key)
        for key in fresh:
            title = "model_proctor: stop-severity escalation"
            body = (f"{key} in {Path(str(entry.get('state_dir'))).name} is "
                    f"unresolved. Advancement is suppressed until the owner "
                    f"clears it.")
            channel = "dry-run" if dry_run else toast(title, body)
            findings = [{"key": key, "title": title, "body": body,
                         "channel": channel}]
            result = client.submit("loop_notify", {
                "loop_id": entry.get("loop_id"), "findings": findings,
                "session_id": payload.get("session_id"),
                "cwd": payload.get("cwd"), "at": at, "repeat_ms": repeat_ms,
                "actor_role": "owner"}, timeout=wait_seconds)
            requests.append({"key": key, "state": result.get("state"),
                             "request": result.get("request")})
            toasted.append({"key": key, "channel": channel})
    action = "toasted" if toasted else "silent"
    return {"action": action, "toasted": toasted, "silent": silent,
            "mode": MODE_CONTROL, "requests": requests,
            "toast_delivery": loop_spec.TOAST_DELIVERY}


# ── status ──────────────────────────────────────────────────────────────
def status(state_dir, *, state_root=None, control_db=None):
    """Read-only, and it says which mode it read (files or control.db)."""
    state = Path(state_dir)
    store = store_for(state, state_root, control_db)
    if store.mode == MODE_CONTROL:
        return _status_store(store, state)
    installed = load_installed(state)
    run = read_json(state / JOB0_RUN, {}) or {}
    allowed, reason = advancement_allowed(state, state_root=state_root,
                                          control_db=control_db)
    return {
        "mode": MODE_FILES,
        "state_dir": str(state),
        "session_id": installed.get("session_id"),
        "bound_at": installed.get("bound_at"),
        "prompt_sha256": installed.get("prompt_sha256"),
        "job0": {"verdict": run.get("verdict"), "finished_at": run.get("finished_at"),
                 "stops": run.get("stops")},
        "advancement": {"allowed": allowed, "reason": reason},
        "unresolved_stops": [k for k in stop_keys(state)
                             if k not in cleared_keys(state)],
        "drift_guard_scope": loop_spec.DRIFT_GUARD_SCOPE,
        "toast_delivery": loop_spec.TOAST_DELIVERY,
    }


def _status_store(store, state_dir):
    client = _loop_state().LoopClient(store)
    snapshot = client.snapshot()
    entry = None
    if snapshot.reason not in _UNREADABLE_SNAPSHOT:
        entry = _snapshot_loop(client, loop_id_of(state_dir))
    if snapshot.reason in _UNREADABLE_SNAPSHOT:
        state = {"allowed": False, "reason": snapshot.reason}
    elif entry is None:
        state = {"allowed": True, "reason": "not_bound"}
    elif snapshot.stale:
        state = {"allowed": False, "reason": "snapshot_stale:tick=%s"
                 % snapshot.tick}
    else:
        state = entry.get("advancement") or {"allowed": False,
                                            "reason": "job0_never_ran"}
    entry = entry or {}
    job0 = entry.get("job0") or {}
    return {
        "mode": MODE_CONTROL,
        "store": str(store.db),
        "snapshot": {"tick": snapshot.tick, "tick_at": snapshot.tick_at,
                     "stale": snapshot.stale, "reason": snapshot.reason},
        "state_dir": str(state_dir),
        "session_id": entry.get("session_id"),
        "bound_at": entry.get("bound_at"),
        "prompt_sha256": entry.get("prompt_sha256"),
        "revision": entry.get("revision"),
        "job0": {"verdict": job0.get("verdict"),
                 "finished_at": job0.get("finished_at"),
                 "stops": job0.get("stops")},
        "advancement": state,
        "unresolved_stops": list(entry.get("unresolved_stops") or []),
        "jobs": entry.get("jobs") or [],
        "drift_guard_scope": loop_spec.DRIFT_GUARD_SCOPE,
        "toast_delivery": loop_spec.TOAST_DELIVERY,
    }


# ── CLI ────────────────────────────────────────────────────────────────
def _parser():
    parser = argparse.ArgumentParser(
        prog="loopctl",
        description="Deterministic half of the unified session controller loop.")
    sub = parser.add_subparsers(dest="command", required=True)

    bind_cmd = sub.add_parser("bind", help="validate a spec and render the prompt")
    bind_cmd.add_argument("--spec", required=True)
    bind_cmd.add_argument("--workspace", default=None,
                          help="proctored workspace; state_dir inside it is "
                               "refused (TOOL-014)")
    bind_cmd.add_argument("--print-prompt", action="store_true")
    _store_arguments(bind_cmd)

    job0_cmd = sub.add_parser("job0", help="run the wirewatch evaluator")
    job0_cmd.add_argument("--state-dir", required=True)
    job0_cmd.add_argument("--spec", default=None)
    job0_cmd.add_argument("--session", default=None)
    job0_cmd.add_argument("--sessions-root", default=None)
    job0_cmd.add_argument("--wire", action="append", default=None,
                          help="explicit wire path (repeatable); default is "
                               "the spec's wire globs")
    job0_cmd.add_argument("--journal", default=None)
    job0_cmd.add_argument("--cwd-boundary", default=None,
                          help="workspace boundary for the TOOL-014 check")
    job0_cmd.add_argument("--json", action="store_true")
    _store_arguments(job0_cmd)

    adv_cmd = sub.add_parser("advancement",
                             help="may this fire spawn a worker? (fail closed)")
    adv_cmd.add_argument("--state-dir", default=None)
    adv_cmd.add_argument("--state-root", default=None)
    adv_cmd.add_argument("--control-db", default=None)
    adv_cmd.add_argument("--session", default=None,
                         help="the session asking; needed in control.db mode "
                              "when no state dir is given")
    adv_cmd.add_argument("--json", action="store_true")

    verify_cmd = sub.add_parser("verify", help="drift check (accident detection)")
    verify_cmd.add_argument("--state-dir", required=True)
    verify_cmd.add_argument("--spec", default=None)
    _store_arguments(verify_cmd)

    clear_cmd = sub.add_parser("clear", help="owner-issued counted clear")
    clear_cmd.add_argument("--state-dir", required=True)
    clear_cmd.add_argument("--id", required=True, dest="key")
    clear_cmd.add_argument("--reason", required=True)
    _store_arguments(clear_cmd)

    import_cmd = sub.add_parser(
        "import", help="cross one state root from files to control.db (once)")
    import_cmd.add_argument("--state-root", default=None)
    import_cmd.add_argument("--state-dir", action="append", default=None,
                            help="a bound state dir (repeatable)")
    import_cmd.add_argument("--journal", action="append", default=None,
                            help="a runner journal.jsonl (repeatable)")
    import_cmd.add_argument("--all", action="store_true",
                            help="every bound state dir under the root")
    import_cmd.add_argument("--control-db", default=None)

    tick_cmd = sub.add_parser(
        "tick", help="apply the spooled requests and publish one snapshot")
    tick_cmd.add_argument("--state-root", default=None)
    tick_cmd.add_argument("--control-db", default=None)
    tick_cmd.add_argument("--limit", type=int, default=200)

    notify_cmd = sub.add_parser("notify", help="SessionHeartbeat hook entrypoint")
    notify_cmd.add_argument("--state-root", default=None)
    notify_cmd.add_argument("--state-dir", default=None)
    notify_cmd.add_argument("--repeat-minutes", type=int,
                            default=NOTIFY_REPEAT_MINUTES)
    notify_cmd.add_argument("--no-toast", action="store_true")
    notify_cmd.add_argument("--dry-run", action="store_true")
    notify_cmd.add_argument("--control-db", default=None)

    status_cmd = sub.add_parser("status", help="read-only state snapshot")
    status_cmd.add_argument("--state-dir", required=True)
    _store_arguments(status_cmd)
    return parser


def _store_arguments(parser):
    """Where the store is, for the commands that may be in either mode."""
    parser.add_argument("--state-root", default=None,
                        help="the loop root (default: the state dir's parent, "
                             "else MODEL_PROCTOR_LOOP_ROOT, else paths.py)")
    parser.add_argument("--control-db", default=None,
                        help="the store file (default: <root>/control.db if it "
                             "exists, else files mode)")


def import_files(state_root=None, state_dirs=(), journals=(), control_db=None,
                 every=False):
    """The one crossing: the files onto the one store, their names kept aside."""
    root = (Path(state_root).expanduser() if state_root
            else default_state_root())
    client = _loop_state()
    db = (Path(control_db).expanduser() if control_db
          else client.default_store_path())
    _check_path(db, root)
    if every:
        marker = client.read_marker(root)
        # a kill during the renames leaves installed.json.imported behind and
        # (before the CLI publishes) no snapshot, so `--all` finds dirs by the
        # files it can see and by the store's rows, whichever answers
        bound = []
        for name in ("installed.json", "installed.json" + IMPORT_SUFFIX):
            for path in root.glob("*/" + name):
                if path.parent not in bound:
                    bound.append(path.parent)
        if marker is not None:
            store = client.store_for(root)
            for entry in (client.LoopClient(store).loops().values()):
                state_dir = entry.get("state_dir")
                if state_dir and Path(state_dir) not in bound:
                    bound.append(Path(state_dir))
        state_dirs = list(state_dirs or ()) + [str(one) for one in bound]
    if not state_dirs and not journals:
        raise SystemExit(json.dumps(
            {"error": "nothing_to_import",
             "detail": "name --state-dir, --journal or --all"}, sort_keys=True))
    try:
        result = client.import_files(root, state_dirs=state_dirs,
                                     journals=journals or (), db=db,
                                     source_loopctl=str(Path(__file__).resolve()))
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(json.dumps(
            {"error": "import_refused",
             "detail": f"{type(exc).__name__}: {exc}"}, sort_keys=True))
    # the board at once: the gate must not read "unbound" between the crossing
    commands = commands_for(client.Store(MODE_CONTROL, root, db))
    try:
        commands.publish()
    finally:
        commands.close()
    result["snapshot"] = str(Path(db).parent / "snapshot.json")
    return result


def tick(state_root=None, control_db=None, limit=200):
    """One governor tick: `StateCommands.take()` with the loop's handlers."""
    store = store_for(None, state_root, control_db)
    if store.mode != MODE_CONTROL:
        raise SystemExit(json.dumps(
            {"error": "no_store",
             "detail": f"{store.loop_root} has not been moved to a store; "
                       f"nothing to apply"}, sort_keys=True))
    _check_path(store.snapshot, store.loop_root)
    commands = commands_for(store)
    try:
        answers, named = commands.take()
    finally:
        commands.close()
    return {"mode": MODE_CONTROL, "store": str(store.db),
            "snapshot": str(store.snapshot),
            "applied": [{"request_id": one.request_id, "ok": one.ok,
                         "code": one.code} for one in answers],
            "named": named}


def main(argv=None):
    args = _parser().parse_args(argv)
    store_args = {"state_root": getattr(args, "state_root", None),
                  "control_db": getattr(args, "control_db", None)}

    if args.command == "bind":
        spec = loop_spec.spec_from_json_file(args.spec)
        result = bind(spec, workspace=args.workspace, spec_path=args.spec,
                      **store_args)
        print(json.dumps(result, indent=2, sort_keys=True))
        if args.print_prompt:
            print(loop_spec.render_prompt(spec))
        # a spooled bind is named, never reported as done: exit 3, with the
        # request path in the JSON, until a governor tick applies it
        return 0 if result.get("applied", True) else EXIT_PENDING

    if args.command == "job0":
        spec = loop_spec.load_spec(args.spec) if args.spec else None
        result = job0(args.state_dir, spec=spec, wires=args.wire,
                      journal=args.journal, cwd_boundary=args.cwd_boundary,
                      session_id=args.session, sessions_root=args.sessions_root,
                      **store_args)
        print(result["line"])
        if args.json:
            print(json.dumps({k: v for k, v in result.items() if k != "line"},
                             indent=2, sort_keys=True, default=str))
        return result["exit_code"]

    if args.command == "advancement":
        if args.state_dir:
            allowed, reason = advancement_allowed(args.state_dir,
                                                  state_root=args.state_root,
                                                  control_db=args.control_db)
        elif not args.session:
            # a whole-root question with no session names nobody: that is a
            # wrong call, not an allow (review R6)
            print(json.dumps(
                {"error": "wrong_call",
                 "detail": "advancement needs --state-dir, or --state-root "
                           "with --session"}, sort_keys=True))
            return EXIT_USAGE
        else:
            root = args.state_root or default_state_root()
            allowed, reason = advancement_for_session(
                root, args.session, control_db=args.control_db)
        answer = {"allowed": allowed, "reason": reason}
        if not allowed:
            # the way out rides along only in store mode: files mode's CLI
            # output is byte for byte the base's (review A, D)
            marker = None
            store_path = None
            try:
                if args.state_dir:
                    found = store_for(args.state_dir, args.state_root or None,
                                      args.control_db)
                else:
                    found = store_for(None, args.state_root or
                                      default_state_root(), args.control_db)
                mode = found.mode
                store_path = str(found.db) if found.db is not None else None
                try:
                    marker = _loop_state().read_marker(found.loop_root)
                except Exception:
                    marker = None
            except (SystemExit, Exception):
                # a refusal (e.g. renamed files without a marker) already got
                # its answer above; asking a second time must not turn it into
                # a traceback the hook reads as "no decision"
                mode = None
            if mode == MODE_CONTROL:
                try:
                    hint = _loop_state().way_out(reason, marker=marker,
                                                 store=store_path)
                except Exception:
                    hint = None
                if hint:
                    answer["hint"] = hint
        print(json.dumps(answer, sort_keys=True))
        return 0

    if args.command == "verify":
        spec = spec_for_state(args.state_dir, args.spec,
                              store=store_for(args.state_dir,
                                              root=args.state_root,
                                              control_db=args.control_db))
        outcome, detail = drift_check(args.state_dir, spec, **store_args)
        installed = load_installed(args.state_dir)
        print(verdict_line("JOB4", outcome, reason=detail,
                           scope="accident-detection-only",
                           key=(installed.get("prompt_sha256") or "-")[:12]))
        return EXIT_BY_OUTCOME[outcome] if outcome in EXIT_BY_OUTCOME else 0

    if args.command == "clear":
        result = clear_key(args.state_dir, args.key, args.reason, **store_args)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("cleared") else 1

    if args.command == "import":
        result = import_files(args.state_root, state_dirs=args.state_dir or (),
                              journals=args.journal or (),
                              control_db=args.control_db, every=args.all)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0

    if args.command == "tick":
        result = tick(args.state_root, control_db=args.control_db,
                      limit=args.limit)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0

    if args.command == "notify":
        raw = sys.stdin.read()
        if not raw.strip():
            print(json.dumps({"action": "noop", "reason": "empty_payload"}))
            return 0
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            print(json.dumps({"action": "noop", "reason": "unparseable_payload"}))
            return 0
        if not isinstance(payload, dict):
            print(json.dumps({"action": "noop", "reason": "unexpected_payload"}))
            return 0
        toast = None
        if args.no_toast:
            toast = lambda title, body: "suppressed"  # noqa: E731
        result = notify(payload, state_root=args.state_root,
                        state_dir=args.state_dir, toast=toast,
                        repeat_ms=args.repeat_minutes * 60 * 1000,
                        dry_run=args.dry_run, control_db=args.control_db)
        print(json.dumps(result, sort_keys=True))
        return 0

    if args.command == "status":
        print(json.dumps(status(args.state_dir, **store_args), indent=2,
                         sort_keys=True))
        return 0

    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
