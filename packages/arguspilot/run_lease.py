#!/usr/bin/env python3
"""run_lease — the shipped launcher: gate, lease, brief, child (STO-2, RUN-1).

One run of this harness is one process tree, and the order here is the rule:

  1. **the gate**, `packages/arguspilot/launch_gate.require_launch` — the lock
     against this machine, every enabled surface's producer, every named
     credential (RUN-1). A refusal returns exit 4 and nothing has started;
  2. **the lease**, `core/lease_store.LeaseStore.acquire` on `control.db`,
     taken **before the first process**. The scope is the run's **resolved
     tree** and nothing else, and a refusal is met the way
     `core/definitional.py:525-550` meets it: **one reclaim** of every lease the
     store says conflicts with that tree (the same folder, a parent or a child,
     by the store's own rule) and **one more acquire**. A lease that survives
     that is named with its scope and its end;
  3. **the brief**, `packages/arguspilot/brief.write`, delivered as a **file**
     whose absolute path replaces the `{brief}` element of the argv (RUN-2);
  4. **the child**, spawned by `brief.argv` (so a batch file, a shell, or an
     element at the 8191-character window is refused before any spawn), recorded
     by one `add_process` call with its pid **and** creation time (4.3a item 6);
  5. **release by the owner**, `core/definitional.py`'s own `_release_lease`
     (ten tries, half a second apart), and the run's verdict.

**One frame.** Everything between the first argument read and the returned
report stands in a single `try`, so no fault escapes as a traceback:

  * a known refusal (`launch_gate.LaunchRefused`, `brief.BriefRefused`, the
    store's codes) becomes `RunRefused` with **its own code**, exit 4,
    `started: false`;
  * anything else (`OSError`, `sqlite3.Error`, `AttributeError`, `ValueError`,
    ...) becomes one typed refusal whose detail carries the exception's type;
  * the same `finally` runs in every case: a child that was **started and not
    recorded** is killed with its tree and waited for with a bound, and the lease
    is given back (retried) or the refusal names that it was not.

After the child has run, a fault in the release or in the overdue read never
hides the report: the run's own result is printed with the fault named beside
it, and the exit is 5.

**A run that dies leaves its lease to the lease rules.** There is no `atexit`
hook, no signal handler and no sweeper here; the next `start` on that tree (or
on an overlapping one) makes the one reclaim and one acquire above.

Exit codes, so a refusal cannot be mistaken for a child's own failure:

  * 0 — the child exited 0 **and** the lease was released;
  * 4 — refused, nothing started (`started: false` in the JSON);
  * 5 — the run started and did not end cleanly: `child_failed` (with
    `child_exit`), `lease_not_released`, `lease_ended_elsewhere`, and
    `run_interrupted` when the launcher's own wait was interrupted and the
    child was killed;
  * `status`: 0 no page row, 1 a page row.

CLI:
  python packages/arguspilot/run_lease.py start --kind suite|ab --owner ID
      --ttl-seconds N [--config PATH] [--db PATH] [--tree DIR] [--target ITEM]
      [--out DIR] [--brief-file PATH] [--session-id ID] [--output FILE]
      (--limit NAME=VALUE)... [--child-log PATH] [--json] -- <argv...>
  python packages/arguspilot/run_lease.py status --db PATH [--now UTC] [--json]
  python packages/arguspilot/run_lease.py end-overdue --db PATH --lease ID
      --reason TEXT [--actor NAME] [--json]

A `suite`, `ab` or `ci` lease whose runner is gone leaves its tree blocked for
ever; `end-overdue` is its one way out, through the store's own writers (the
recorded processes all dead: `reclaim`; no process row: `release_overdue` with
the actor and reason), and `status`'s page names the line.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import subprocess
import sys

# 54: a command run inside a project writes nothing into it — set before the
# first harness module is imported, or the import itself leaves __pycache__.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
for _path in (str(_ROOT / "core"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import brief as brief_mod  # noqa: E402
import definitional  # noqa: E402
import interfaces as ifc  # noqa: E402
import launch_gate  # noqa: E402
import lease_store  # noqa: E402
import paths  # noqa: E402
import sandbox as sandbox_module  # noqa: E402
import state_schema as schema  # noqa: E402

# The controls this module ships, read by core/control_registry.py.
CONTROLS = ("ctl-sto-2-run-ttl", "ctl-sto-2-run-child-exit")
KINDS = ("suite", "ab")
#: A run's child is a worker: the pin table's own role for it (RUN-4).
PIN_ROLE = "worker"
EXIT_OK = 0
EXIT_REFUSED = 4
EXIT_STARTED_FAILED = 5
EXIT_PAGE = 1
ROLE = "worker"
# How long a child gets to end after a kill before the refusal says it may live.
KILL_WAIT_SECONDS = 30
# The smallest lease this launcher takes: a run that ends before its first
# second would be overdue from the start (N2).
MIN_TTL_SECONDS = 1


class RunRefused(RuntimeError):
    """The launcher refused; `started` says whether a child of this run ran."""

    def __init__(self, code, detail=None, started=False, report=None):
        self.code = code
        self.detail = detail or ""
        self.started = bool(started)
        self.report = dict(report or {})
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


class _LeaseHolder:
    """The only member `Definitional._release_lease` reads: a store to release on."""

    def __init__(self, store):
        self._store = store

    def _leases_or_open(self):
        return self._store


def _release_lease(store, lease):
    """Release through `core/definitional.py`'s retry (no second copy of it).

    Returns None when the lease is released, or (code, detail) when it is not.
    """
    return definitional.Definitional._release_lease(_LeaseHolder(store), lease)


def _release_quietly(store, lease, reason):
    """Give a lease back on a refusing path; returns True when it is released."""
    try:
        return _release_lease(store, lease) is None
    except Exception:                      # noqa: BLE001 - the refusal below wins
        return False


def _refused(exc, started=False):
    return RunRefused(exc.code, exc.detail, started=started)


def _as_refusal(exc, started, report=None):
    """Any exception as one typed refusal, with its own code when it has one."""
    if isinstance(exc, RunRefused):
        exc.started = exc.started or started
        if report:
            exc.report.update(report)
        return exc
    for kind, code in ((launch_gate.LaunchRefused, None),
                       (brief_mod.BriefRefused, None),
                       (schema.SchemaRefused, "store_refused"),
                       (ifc.InterfaceRefused, None)):
        if isinstance(exc, kind):
            own = code or getattr(exc, "code", None) or "run_refused"
            detail = getattr(exc, "detail", "") or str(exc)
            return RunRefused(own, detail, started=started, report=report)
    return RunRefused("run_failed", f"{type(exc).__name__}: {exc}",
                      started=started, report=report)


def _tree(tree):
    """The run's tree: resolved, and a folder that exists."""
    path = Path(tree or os.getcwd()).resolve()
    if not path.is_dir():
        raise RunRefused("tree_not_a_directory",
                         f"{path} is not a folder; a run works in a tree")
    return path


def _out(out, sandbox_root=None):
    """The run's own folder: resolved, never a file, and inside a dry run's box.

    STO-1: a dry run writes nothing outside its sandbox. The sandbox root is the
    one place that rule is applied to the launcher's own writes (the brief, the
    child's log); Sandbox.path refuses the escape.
    """
    if out is None:
        return None
    path = Path(out).resolve()
    if path.exists() and not path.is_dir():
        raise RunRefused("out_not_a_directory",
                         f"{path} is a file; the brief is written into a folder")
    if sandbox_root is not None:
        box = sandbox_module.Sandbox(Path(sandbox_root).resolve())
        try:
            relative = path.relative_to(box.root)
            checked = box.path(*relative.parts)
        except (ValueError, sandbox_module.SandboxRefused) as exc:
            raise RunRefused("sandbox_escape",
                             f"{path} is not inside the dry run's sandbox "
                             f"{box.root} ({exc})") from None
        return Path(checked).resolve()
    return path


def _db(config, db, environ):
    """The control store: resolved, and never a folder."""
    if db:
        path = Path(db).resolve()
    else:
        name = (config.control_db_name()
                if isinstance(config, launch_gate.LaunchConfig) else None)
        if not name:
            raise RunRefused("store_not_named",
                             "no --db and the launch config names no control_db")
        path = (Path(paths.get("state", environ)) / name).resolve()
    if path.exists() and path.is_dir():
        raise RunRefused("store_refused", f"{path} is a folder, not a store")
    return path


def _child_log(child_log, out, db):
    """Where the child's own output goes, so `--json` stays parseable."""
    if child_log:
        path = Path(child_log).resolve()
    elif out is not None:
        path = out / "child.log"
    else:
        path = db.parent / f"{db.stem}-child.log"
    if path.exists() and path.is_dir():
        raise RunRefused("child_log_not_a_file",
                         f"{path} is a folder; the child's output goes to a file")
    return path


def _overlaps(one, scope):
    """The store's folder rule, read from the two path keys it stores."""
    left, right = str(one).lower(), str(scope).lower()
    return (left == right or left.startswith(right + os.sep)
            or right.startswith(left + os.sep))


def _holders(store, scope):
    """Every held lease the store refuses this tree for: the scope and its neighbours."""
    return [one for one in store.held() if _overlaps(one.scope, scope)]


def _acquire(store, kind, scope, owner, ttl_seconds):
    """One lease, or one reclaim of the conflicting ones and one more try (STO-2)."""
    try:
        return store.acquire(kind, scope, owner, ttl_seconds=ttl_seconds)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise
    held = _holders(store, scope)
    for one in held:
        # the store refuses by itself while the holder lives or is not expired
        try:
            store.reclaim(one.lease_id, ())
        except ifc.InterfaceRefused:
            continue
    try:
        return store.acquire(kind, scope, owner, ttl_seconds=ttl_seconds)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise
        still = _holders(store, scope)
        names = ", ".join(f"{one.scope} held by {one.owner_id} until {one.ends_at}"
                          for one in still) or "a holder this launcher cannot name"
        raise RunRefused(
            ifc.LEASE_HELD,
            f"the tree {scope} is leased: {names}; a child of that run may still "
            f"live, so this run waits until the end above", started=False) from None


def _kill_tree(pid):
    """End a child this launcher started, with its descendants; (ok, detail)."""
    try:
        run = subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))],
                             capture_output=True, timeout=60)
    except Exception as exc:                # noqa: BLE001 - a kill that cannot say
        return False, f"{type(exc).__name__}: {exc}"
    if run.returncode != 0:
        return False, (run.stderr or run.stdout or "").decode(
            "utf-8", "replace").strip()[:200] or f"taskkill exit {run.returncode}"
    return True, ""


def _wait_bounded(child, timeout=KILL_WAIT_SECONDS):
    """Wait for a child; (True, exit code) or (False, None) when it outlives the bound."""
    try:
        return True, child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, None
    except Exception:                      # noqa: BLE001 - a wait that cannot say
        return False, None


def _child_argv(document, brief_path, argv):
    """The argv with `{brief}` and `{python}` replaced, then validated."""
    pieces = [str(one) for one in argv]
    pieces = [sys.executable if one == "{python}" else one for one in pieces]
    if not pieces or pieces[0].startswith("-"):
        raise RunRefused(
            "argv_target_missing",
            f"the run's argv starts with {pieces[0]!r}, which is not a program; "
            f"a launcher option after `--` is a mistake, not a target"
            if pieces else "the run names no child")
    if brief_path is not None:
        text = (document or "").decode("utf-8")
        body = text.split("\n\n", 1)[-1].strip()
        for element in pieces:
            plain = element.replace("\r\n", "\n").replace("\r", "\n")
            if len(body) >= 40 and body in plain:
                raise RunRefused(
                    "argument_delivery_refused",
                    "the argv carries the brief's own text; the brief travels "
                    "as its file (a {brief} element), never on the command line")
        if "{brief}" not in pieces:
            raise RunRefused(
                "brief_not_named",
                "a brief was prepared but the argv carries no {brief} element, "
                "so the child would never read it")
        pieces = [str(brief_path) if one == "{brief}" else one for one in pieces]
    try:
        return brief_mod.argv(pieces[0], pieces[1:])
    except brief_mod.BriefRefused as exc:
        raise _refused(exc) from None


def start(argv, *, kind, owner, ttl_seconds=None, config=None, db=None, tree=None,
          out=None, brief_text=None, session_id=None, output_file=None,
          limits=None, target=None, observed=None, lock=None, environ=None,
          store=None, child_log=None, sandbox_root=None, perf_claim_id=None,
          perf_statement=None):
    """Gate, lease, brief, child, record, release. Returns the run's report.

    `observed` is a readings mapping for a test or a CI node: a CLI invocation
    never takes one (r49) — the shipped command measures this machine.
    """
    try:
        return _start(argv, kind=kind, owner=owner, ttl_seconds=ttl_seconds,
                      perf_claim_id=perf_claim_id,
                      perf_statement=perf_statement,
                      config=config, db=db, tree=tree, out=out,
                      brief_text=brief_text, session_id=session_id,
                      output_file=output_file, limits=limits, target=target,
                      observed=observed, lock=lock, environ=environ,
                      store=store, child_log=child_log,
                      sandbox_root=sandbox_root)
    except RunRefused:
        raise
    except BaseException as exc:            # noqa: BLE001 - the frame of last resort
        raise _as_refusal(exc, started=False) from None


def _perf_claim(db_path, measurement_id, tree, statement=None):
    """PUB-1d: the run's own store, read by `perf_claim`, over the runner's row.

    The claim is built from what the row holds (the measurement's id, its
    script and its two candidates' results) and the tree's head as the script's
    commit; `perf_claim.claim` then answers. A refused claim never fails the run:
    it is named in the report with the reader's own reason.
    """
    import perf_claim
    try:
        conn = schema.open_control(Path(db_path))
        try:
            row = conn.execute(
                "SELECT script_sha256, results FROM measurements WHERE id=?",
                (measurement_id,)).fetchone()
        finally:
            conn.close()
    except Exception as exc:                     # noqa: BLE001 - the store's words
        return {"ok": False, "code": getattr(exc, "code", None)
                or type(exc).__name__, "detail": str(exc)[:300]}
    if row is None:
        return {"ok": False, "code": "unknown_measurement",
                "detail": "the store holds no %r" % (measurement_id,)}
    try:
        results = json.loads(row["results"] or "{}")
    except ValueError:
        results = {}
    arms = sorted(results) if isinstance(results, dict) else []
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(tree),
                          capture_output=True, text=True, timeout=120)
    commit = (head.stdout or "").strip()
    document = {"schema": perf_claim.SCHEMA,
                "claim_id": "run-%s" % (measurement_id,),
                "statement": statement or (
                    "the two arms of %s differ in their measured work"
                    % (measurement_id,)),
                "arms": arms,
                "measurement": {"measurement_id": measurement_id,
                                "script_sha256": row["script_sha256"],
                                "script_commit": commit,
                                "results": results}}
    try:
        answer = perf_claim.claim(document, store=str(db_path), repo=str(tree))
    except perf_claim.Refused as exc:
        return {"ok": False, "code": exc.code, "detail": exc.detail}
    return {"ok": bool(answer.ok), "detail": answer.detail,
            "measurement_id": answer.measurement_id,
            "arms": sorted(answer.results)}


def _child_home(out_path, kind, report, db_path=None, lock_path=None,
                environ=None):
    """RUN-4: the child's isolated home and its pinned skills — every run.

    The delegate's own rule, on the launcher's path: `core/skill_pins.seed_from_
    shipped_lock` seeds the role's skills into the home and records their hashes
    in `skills.pins.json`. A pin that cannot be seeded refuses the run
    (`PinRefused`), because a child runs on its pinned skills and there is no
    exception for a run with no `--out`: that home goes under the run's own
    state folder (`<store>/homes/<run>`), which the launcher already writes its
    child log beside.

    Two facts come from the run, not from the machine: the lock the run was
    started with (`--lock`, the reviewed file that says what a child may run
    with) and the environment it was started in (the skills root). Neither is
    re-derived here, so a run of a named lock seeds that lock's pins.
    """
    import uuid
    import skill_pins
    if out_path is not None:
        home = Path(out_path) / "home"
    else:
        base = Path(db_path).parent if db_path else Path.cwd()
        home = base / "homes" / ("run-%s" % (uuid.uuid4().hex[:12],))
    home.mkdir(parents=True, exist_ok=True)
    try:
        record = skill_pins.seed_from_shipped_lock(home, PIN_ROLE,
                                                   lock_path=lock_path,
                                                   environ=environ)
    except skill_pins.PinRefused as exc:
        raise RunRefused("skill_pins",
                         "the child's pinned skills are not the locked ones: %s"
                         % (exc,)) from None
    report["child_home"] = {"state": "seeded", "path": str(home),
                            "skills_pinned": record.get("skills"),
                            "role": record.get("role"),
                            "where": "out" if out_path is not None else "state"}
    return home, record


def _remove_home(home, report):
    """The home this run made under the store's folder, removed once the child ended.

    Nothing else cleans that folder, so the run that made it removes it — only
    that one, and only after the child has ended. A removal that fails is named
    in the report (`child_home.remove_refused`) and never fails the run: the
    child has already run, and a leftover folder is an operator's to sweep.
    """
    import shutil
    record = report.setdefault("child_home", {})
    try:
        shutil.rmtree(str(home))
        record["removed"] = True
    except OSError as exc:                       # noqa: BLE001 - named, not raised
        record["removed"] = False
        record["remove_refused"] = "%s: %s" % (type(exc).__name__, exc)
    return record


def _child_environment(child_home):
    """The child's environment: its own home when one was seeded (RUN-4)."""
    env = dict(os.environ)
    if child_home is not None:
        env["KIMI_CODE_HOME"] = str(child_home)
    return env


def _start(argv, *, kind, owner, ttl_seconds, config, db, tree, out, brief_text,
           session_id, output_file, limits, target, observed, lock, environ,
           store, child_log, sandbox_root=None, perf_claim_id=None,
           perf_statement=None):
    """The body; every fault inside it is turned into `RunRefused`."""
    # -- everything checkable, before a store is opened or a lease is taken --
    if kind not in KINDS:
        raise RunRefused("run_kind_refused", f"{kind!r} is not one of {list(KINDS)}")
    if not argv:
        raise RunRefused("argv_target_missing", "the run names no child")
    if ttl_seconds is None:
        raise RunRefused("ttl_required",
                         "a run names how long its lease may live "
                         "(--ttl-seconds): a lease with no end can only be "
                         "released, never reclaimed")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) \
            or ttl_seconds < MIN_TTL_SECONDS:
        raise RunRefused("ttl_too_short",
                         f"a lease of {ttl_seconds!r} s is overdue from its first "
                         f"second; the smallest is {MIN_TTL_SECONDS}")
    tree_path = _tree(tree)
    out_path = _out(out, sandbox_root)
    if brief_text is not None and out_path is None:
        raise RunRefused("brief_folder_missing",
                         "a brief needs --out: the run's own folder")
    cfg = config if isinstance(config, launch_gate.LaunchConfig) else (
        launch_gate.load_config(config))
    db_path = _db(cfg, db, environ)
    log_path = _child_log(child_log, out_path, db_path)
    document = None
    brief_path = None
    if brief_text is not None:
        document, relay_id = brief_mod.render(
            brief_text, session_id=session_id, output_file=output_file,
            limits=limits or {})
        brief_path = out_path / f"brief-{relay_id}.md"
    argv_list = _child_argv(document, brief_path, argv)
    gate_report = launch_gate.require_launch(cfg, lock=lock, observed=observed,
                                             environ=environ,
                                             repo=str(tree_path))
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = open(log_path, "ab")
    except OSError as exc:
        raise RunRefused("child_log_unwritable",
                         f"{log_path}: {type(exc).__name__}: {exc}") from None

    # -- the lease, then one frame for everything it holds --
    owns_store = store is None
    scope_key = str(tree_path)
    report = {"kind": kind, "owner": owner, "tree": scope_key,
              "scope": scope_key, "control_db": str(db_path), "target": target,
              "child_log": str(log_path), "gate": gate_report, "lease": None,
              "brief": None, "child": None, "child_exit": None,
              "started": False, "released": False, "overdue": []}
    held = None
    lease = None
    made_home = None
    child = None
    identity = None
    recorded = False
    started = False
    waited = None
    try:
        if owns_store:
            held = lease_store.LeaseStore(db_path, create=True)
        else:
            held = store
        lease = _acquire(held, kind, scope_key, owner, ttl_seconds)
        report["lease"] = {"id": lease.lease_id, "kind": lease.kind,
                           "scope": lease.scope, "ends_at": lease.ends_at}
        if brief_text is not None:
            written = brief_mod.write(brief_text, out_path,
                                      session_id=session_id,
                                      output_file=output_file,
                                      limits=limits or {})
            report["brief"] = written.as_dict()
        # RUN-4: the child's own home, seeded with the role's pinned skills
        # before the child exists — a pin drift refuses the run here
        child_home, pinned = _child_home(out_path, kind, report,
                                         db_path=db_path, lock_path=lock,
                                         environ=environ)
        made_home = child_home if (report.get("child_home") or {}).get(
            "where") == "state" else None
        if brief_text is not None:
            # RUN-2#5 (R24): the child is about to be started on the kept file.
            # One byte changed between the write and here refuses the start, so
            # the path in the argv and the digest in the report are one object.
            brief_mod.verify(str(written.path), written.digest)
        try:
            child = subprocess.Popen(argv_list, cwd=str(tree_path),
                                     stdout=log_handle, stderr=log_handle,
                                     env=_child_environment(child_home))
        finally:
            log_handle.close()
        started = True
        report["started"] = True
        identity = ifc.ProcessIdentity(child.pid,
                                       ifc.process_creation_time(child.pid))
        held.add_process(lease.lease_id, identity, role=ROLE)
        recorded = True
        report["child"] = {"pid": identity.pid,
                           "created_at": identity.created_at, "role": ROLE}
        waited = child.wait()
    except BaseException as exc:            # noqa: BLE001 - one frame, one refusal
        detail = []
        # The handler itself may not raise: a fault in the cleanup is a line of
        # the refusal, never a second exception.
        try:
            if child is not None and not recorded:
                killed, why = _kill_tree(child.pid)
                ended, code = _wait_bounded(child)
                report["child"] = {"pid": child.pid, "created_at": None,
                                   "role": ROLE, "killed": killed,
                                   "ended": ended, "exit_code": code}
                detail.append(f"the unrecorded child (pid {child.pid}) was "
                              f"{'killed' if killed else 'not killed: ' + why}"
                              f" and {'ended' if ended else 'may still live'}")
            elif child is not None and waited is None:
                killed, why = _kill_tree(child.pid)
                ended, _code = _wait_bounded(child)
                detail.append(f"the recorded child (pid {child.pid}) was "
                              f"{'killed' if killed else 'not killed: ' + why}"
                              f" and {'ended' if ended else 'may still live'}")
        except BaseException as second:     # noqa: BLE001
            detail.append(f"the child could not be ended: "
                          f"{type(second).__name__}: {second}")
        try:
            if lease is not None:
                given_back = _release_quietly(held, lease, "the run refused")
                report["released"] = given_back
                detail.append("the lease was given back" if given_back else
                              "the lease was NOT given back and stays held")
        except BaseException as second:     # noqa: BLE001
            detail.append(f"the lease could not be given back cleanly: "
                          f"{type(second).__name__}: {second}")
        try:
            # the store this run opened is closed before the refusal leaves:
            # a handle left open hides the refusal behind a cleanup error
            if owns_store and held is not None:
                held.close()
        except BaseException as second:     # noqa: BLE001
            detail.append(f"the store could not be closed: "
                          f"{type(second).__name__}: {second}")
        refusal = _as_refusal(exc, started=started,
                              report={"lease": report["lease"],
                                      "child": report["child"],
                                      "scope": scope_key})
        if started and isinstance(exc, KeyboardInterrupt):
            # The launcher's own wait was interrupted: the run started and did
            # not end cleanly, the child was killed above, and the code says so
            # (exit 5) rather than reporting the child's own failure.
            refusal.code = "run_interrupted"
        if started and not recorded and not isinstance(exc, RunRefused):
            # A child that ran and could not be recorded is its own refusal.
            refusal.code = "child_unrecorded"
        if detail:
            refusal.detail = "; ".join([refusal.detail] + detail)
        raise refusal from None
    finally:
        try:
            log_handle.close()
        except Exception:                   # noqa: BLE001
            pass
    report["child_exit"] = waited
    if made_home is not None:
        # the child has ended; the folder this run made under the store goes
        _remove_home(made_home, report)
    if perf_claim_id:
        # PUB-1d: a performance claim is read from THIS run's store, by the
        # shipped reader, over the row the measurement runner wrote
        report["perf_claim"] = _perf_claim(db_path, perf_claim_id, tree_path,
                                           perf_statement)

    # -- after the child ran: a fault here is named beside the report (S2) --
    try:
        outcome = _release_lease(held, lease)
    except BaseException as exc:            # noqa: BLE001
        outcome = ("release_faulted", f"{type(exc).__name__}: {exc}")
    if outcome is None:
        report["released"] = True
    else:
        report["release_refused"] = outcome[0]
        report["release_detail"] = outcome[1]
    try:
        report["overdue"] = held.overdue()
        report["held"] = [one.lease_id for one in _holders(held, scope_key)]
    except BaseException as exc:            # noqa: BLE001
        report["overdue"] = []
        report["held"] = []
        report["overdue_refused"] = f"{type(exc).__name__}: {exc}"
    finally:
        if owns_store:
            try:
                held.close()
            except Exception:               # noqa: BLE001
                pass
    problems = []
    if waited != 0:
        problems.append("child_failed")
    if not report["released"]:
        problems.append("lease_ended_elsewhere"
                        if report.get("release_refused") == ifc.LEASE_NOT_HELD
                        else "lease_not_released")
    report["ok"] = not problems
    report["code"] = problems[0] if problems else None
    report["launcher_exit"] = EXIT_OK if not problems else EXIT_STARTED_FAILED
    return report


#: The leases whose runner can die and leave the tree blocked: a suite, an A/B,
#: a CI slot. A worktree or session lease is the lane's, released by its own stop.
END_KINDS = ("suite", "ab", "ci")


def end_command(path, lease_id):
    """The one line that ends this lease (`end-overdue`), for the page itself."""
    return ("python packages/arguspilot/run_lease.py end-overdue --db %s "
            "--lease %s --reason '<why>'" % (path, lease_id))


def end_overdue(db, lease_id, *, reason, actor="lead"):
    """End one overdue lease whose owner cannot come back (STO-2, RUN-1).

    One id, once, through the store's own writers and no sweep: a lease whose
    owner still lives is refused by the store (`lease_child_alive`), a lease
    before its end is refused (`lease_not_expired`), and a lease of a kind this
    verb does not end is refused here. A lease with recorded processes is
    `reclaim`'d -- every one of them must read dead; one with no process row (a
    kill before the row, a store restored without it) is `release_overdue` with
    the actor and reason the owner's substitute signs.
    """
    if not isinstance(lease_id, str) or not lease_id.strip():
        raise RunRefused("argument_missing", "no --lease to end")
    if not isinstance(reason, str) or not reason.strip():
        raise RunRefused("argument_missing",
                         "no --reason: ending a lease is signed by whoever does it")
    path = Path(db).resolve()
    store = lease_store.LeaseStore(path)
    try:
        held = {one.lease_id: one for one in store.held()}
        lease = held.get(lease_id)
        if lease is None:
            raise RunRefused("lease_not_held",
                             "%s is not a held lease in %s" % (lease_id, path))
        if lease.kind not in END_KINDS:
            raise RunRefused(
                "request_invalid",
                "%s is a %s lease; only %s end with their runner"
                % (lease_id, lease.kind, ", ".join(END_KINDS)))
        recorded = list(lease.processes or ())
        try:
            if recorded:
                ended = store.reclaim(lease_id, live=())
            else:
                ended = store.release_overdue(lease_id, actor, reason, ())
        except ifc.InterfaceRefused as exc:
            raise RunRefused(exc.code, exc.detail or str(exc)) from None
        return {"ok": True, "lease": lease_id, "kind": lease.kind,
                "scope": lease.scope, "owner_id": lease.owner_id,
                "previous_state": lease.state, "state": ended.state,
                "release_owner_id": ended.release_owner_id,
                "release_reason": ended.release_reason,
                "recorded_processes": len(recorded),
                "by": "reclaim" if recorded else "release_overdue",
                "end_command": end_command(path, lease_id)}
    finally:
        store.close()


def status(db, now=None):
    """Held leases and the page rows the store reports (STO-2's fact, not delivery)."""
    path = Path(db).resolve()
    store = lease_store.LeaseStore(path)
    try:
        held = store.held()
        rows = store.overdue(now=now) if now else store.overdue()
        for row in rows:
            if row.get("kind") in END_KINDS:
                row["end_command"] = end_command(path, row["lease_id"])
        return {"ok": not rows,
                "held": [{"id": one.lease_id, "kind": one.kind,
                          "scope": one.scope, "owner_id": one.owner_id,
                          "ends_at": one.ends_at,
                          "processes": [process.as_dict()
                                        for process in one.processes]}
                         for one in held],
                "overdue": rows}
    finally:
        store.close()


def _report_lines(report):
    lines = [f"run {report['lease']['id']} ({report['kind']}) on "
             f"{report['scope']}: lease held, child "
             f"{report['child']['pid']} recorded"]
    if report.get("brief"):
        lines.append(f"brief {report['brief']['relay_id']} "
                     f"{report['brief']['path']} sha256 {report['brief']['digest']}")
    lines.append(f"child exited {report['child_exit']}; released "
                 f"{report['released']}; child output in {report['child_log']}")
    for row in report.get("overdue") or []:
        lines.append(f"PAGE {row['page']} {row['lease_id']} "
                     f"overdue_seconds={row['overdue_seconds']}"
                     + (("; end it: " + end_command(report["control_db"],
                                                    row["lease_id"]))
                        if row.get("lease_id") else ""))
    return lines


def _print_refusal(exc):
    payload = {"ok": False, "code": exc.code, "started": exc.started,
               "detail": exc.detail, "report": exc.report}
    print(json.dumps(payload, indent=2))
    return EXIT_STARTED_FAILED if exc.started else EXIT_REFUSED


def main(given=None):
    parser = argparse.ArgumentParser(description="Run one child under one lease.")
    verbs = parser.add_subparsers(dest="verb", required=True)
    runner = verbs.add_parser("start", help="gate, lease, brief, child, release")
    runner.add_argument("--kind", required=True, choices=list(KINDS))
    runner.add_argument("--owner", required=True)
    runner.add_argument("--ttl-seconds", type=int, default=None,
                        help="how long the lease may live; a run has an end")
    runner.add_argument("--config", default=None)
    runner.add_argument("--db", default=None)
    runner.add_argument("--tree", default=None)
    runner.add_argument("--target", default=None,
                        help="what a targeted run works on; it never moves the scope")
    runner.add_argument("--out", default=None)
    runner.add_argument("--brief-file", default=None)
    runner.add_argument("--session-id", default=None)
    runner.add_argument("--output", default=None)
    runner.add_argument("--limit", action="append", default=[])
    runner.add_argument("--lock", default=None,
                        help="versions.lock.json: the file that gates the run "
                             "and says what the child may run with (RUN-1, RUN-4)")
    runner.add_argument("--child-log", default=None)
    runner.add_argument("--sandbox", default=None,
                        help="a dry run's sandbox root: --out must lie inside it "
                             "(STO-1; nothing outside it is written)")
    runner.add_argument("--perf-claim", default=None,
                        help="a measurement id in this store: the run reads it "
                             "with perf_claim and prints whether the claim "
                             "stands (PUB-1d)")
    runner.add_argument("--perf-statement", default=None,
                        help="the sentence the claim makes about the pair")
    runner.add_argument("--json", action="store_true")
    runner.add_argument("child", nargs=argparse.REMAINDER,
                        help="-- <argv...>")
    ender = verbs.add_parser("end-overdue",
                            help="end one overdue suite/A/B/CI lease whose "
                                 "runner is gone (STO-2)")
    ender.add_argument("--db", required=True)
    ender.add_argument("--lease", required=True)
    ender.add_argument("--reason", required=True,
                       help="why it is ended; the record carries it")
    ender.add_argument("--actor", default="lead")
    ender.add_argument("--json", action="store_true")
    viewer = verbs.add_parser("status", help="held leases and page rows")
    viewer.add_argument("--db", required=True)
    viewer.add_argument("--now", default=None)
    viewer.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] if given is None else list(given))

    if args.verb == "status":
        try:
            report = status(args.db, now=args.now)
        except BaseException as exc:        # noqa: BLE001 - always JSON
            print(json.dumps({"ok": False,
                              "code": getattr(exc, "code", "store_refused"),
                              "detail": f"{type(exc).__name__}: {exc}"}, indent=2))
            return EXIT_REFUSED
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            if not report["held"]:
                # neon finding 12c: a valid invocation answered with nothing at
                # all; the absence of a lease is a fact the verb states
                print("no lease is held")
            for one in report["held"]:
                print(f"held {one['id']} {one['kind']} {one['scope']}")
            for row in report["overdue"]:
                print(f"PAGE {row['page']} {row['lease_id']} "
                      f"overdue_seconds={row['overdue_seconds']}"
                      + (("; end it: " + row["end_command"])
                         if row.get("end_command") else ""))
        return EXIT_PAGE if report["overdue"] else EXIT_OK

    if args.verb == "end-overdue":
        try:
            answer = end_overdue(args.db, args.lease, reason=args.reason,
                                 actor=args.actor)
        except RunRefused as exc:
            return _print_refusal(exc)
        except BaseException as exc:        # noqa: BLE001 - always JSON
            return _print_refusal(_as_refusal(exc, started=False))
        if args.json:
            print(json.dumps(answer, indent=2))
        else:
            print(f"ended {answer['lease']} ({answer['kind']}) on "
                  f"{answer['scope']}: {answer['state']} by {answer['by']}")
        return EXIT_OK

    argv = list(args.child)
    if argv and argv[0] == "--":
        argv = argv[1:]
    limits = {}
    for item in args.limit:
        name, _sep, value = item.partition("=")
        limits[name] = value
    try:
        brief_text = None
        if args.brief_file:
            try:
                brief_text = Path(args.brief_file).read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                raise brief_mod.BriefRefused(
                    "brief_unreadable",
                    f"{args.brief_file}: {type(exc).__name__}: {exc}") from None
        # r49 (RUN-1#3, RUN-5#1): the start measures this machine; the readings
        # are `start(observed=...)`, the function seam, never a CLI option.
        report = start(argv, kind=args.kind, owner=args.owner,
                       ttl_seconds=args.ttl_seconds, config=args.config,
                       db=args.db, tree=args.tree, out=args.out,
                       brief_text=brief_text, session_id=args.session_id,
                       output_file=args.output, limits=limits,
                       target=args.target, lock=args.lock,
                       child_log=args.child_log, sandbox_root=args.sandbox,
                       perf_claim_id=args.perf_claim,
                       perf_statement=args.perf_statement)
    except RunRefused as exc:
        return _print_refusal(exc)
    except BaseException as exc:            # noqa: BLE001 - always JSON
        return _print_refusal(_as_refusal(exc, started=False))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("\n".join(_report_lines(report)))
    return report["launcher_exit"]


if __name__ == "__main__":
    sys.exit(main())
