#!/usr/bin/env python3
"""run_lease — the shipped launcher: gate, lease, brief, child (STO-2, RUN-1).

One run of this harness is one process tree, and the order here is the rule:

  1. **the gate**, `packages/arguspilot/launch_gate.require_launch` — the lock
     against this machine, every enabled surface's producer, every named
     credential (RUN-1). A refusal returns exit 4 and nothing has started;
  2. **the lease**, `core/lease_store.LeaseStore.acquire` on `control.db`,
     taken **before the first process**. The scope is the run's **resolved
     tree** and nothing else: a full run and a targeted run of one tree share
     the key (`run:<path>`, `core/state_schema.py:657`), so the schema's
     one-holder index refuses the second — the refusal is the store's, not a
     check made here. A scope string a caller could choose was removed: it was
     the way round that rule;
  3. **the brief**, `packages/arguspilot/brief.write`, delivered as a **file**
     whose absolute path replaces the `{brief}` element of the argv (RUN-2). An
     argv that carries the brief's own text is refused: that is `argument`
     delivery by another name;
  4. **the child**, spawned by `brief.argv` (so a batch file, a shell, or an
     element at the 8191-character window is refused before any spawn) and
     recorded in the lease by one `add_process` call per process, with its pid
     **and** creation time (4.3a item 6: a reused number is another process);
  5. **release by the owner** when the child exits, and the run's own verdict.

The rules that hold the whole of `start()` together:

  * **everything checkable is checked before the lease** — the tree, the output
    folder, the brief's text, limits and session id, the argv, the gate — so a
    bad input never takes a lease it then has to give back;
  * **after the acquire, one `try`/`finally`**: before the spawn, any failure
    releases the lease, and nothing else can leave it held; after the spawn, a
    child the lease cannot name is killed with its tree and then the lease is
    released;
  * **a busy release is retried** by `core/definitional.py`'s own
    `_release_lease` (ten tries, half a second apart), not a second copy of it;
  * **a run that dies leaves its lease to the lease rules**: there is no
    `atexit` hook, no signal handler and no sweeper here. The next `start` on
    that tree makes **one** `reclaim` of the store's own rule and then one more
    `acquire` (`core/definitional.py:525-550`), which refuses while a child of
    the dead run still lives.

Exit codes, so a refusal cannot be mistaken for a child's own failure:

  * 0 — the child exited 0 **and** the lease was released;
  * 4 — refused, nothing started (`started: false` in the JSON);
  * 5 — the run started and did not end cleanly: `child_failed` (with
    `child_exit`), `lease_not_released`, `lease_ended_elsewhere`,
    `child_unrecorded`;
  * `status`: 0 no page row, 1 a page row.

CLI:
  python packages/arguspilot/run_lease.py start --kind suite|ab --owner ID
      --ttl-seconds N [--config PATH] [--db PATH] [--tree DIR] [--target ITEM]
      [--out DIR] [--brief-file PATH] [--session-id ID] [--output FILE]
      (--limit NAME=VALUE)... [--child-log PATH] [--json] -- <argv...>
  python packages/arguspilot/run_lease.py status --db PATH [--now UTC] [--json]

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import subprocess
import sys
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
import state_schema as schema  # noqa: E402

# The controls this module ships, read by core/control_registry.py.
CONTROLS = ("ctl-sto-2-run-ttl", "ctl-sto-2-run-child-exit")
KINDS = ("suite", "ab")
EXIT_OK = 0
EXIT_REFUSED = 4
EXIT_STARTED_FAILED = 5
EXIT_PAGE = 1
ROLE = "worker"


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
    """Release through `core/definitional.py`'s retry (no second copy of it)."""
    return definitional.Definitional._release_lease(_LeaseHolder(store), lease)


def _release_quietly(store, lease, reason):
    """Give a lease back on a path that is already refusing; a refusal here is lost."""
    try:
        _release_lease(store, lease)
    except Exception:                      # noqa: BLE001 - the refusal below wins
        pass


def _refused(exc, started=False):
    return RunRefused(exc.code, exc.detail, started=started)


def _tree(tree):
    """The run's tree: resolved, and a folder that exists."""
    path = Path(tree or os.getcwd()).resolve()
    if not path.is_dir():
        raise RunRefused("tree_not_a_directory",
                         f"{path} is not a folder; a run works in a tree")
    return path


def _out(out):
    """The run's own folder: resolved, and never a file."""
    if out is None:
        return None
    path = Path(out).resolve()
    if path.exists() and not path.is_dir():
        raise RunRefused("out_not_a_directory",
                         f"{path} is a file; the brief is written into a folder")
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


def _acquire(store, kind, scope, owner, ttl_seconds):
    """One lease, or one reclaim of a dead holder's and one more try (STO-2)."""
    try:
        return store.acquire(kind, scope, owner, ttl_seconds=ttl_seconds)
    except ifc.InterfaceRefused as exc:
        if exc.code != ifc.LEASE_HELD:
            raise
    held = list(store.held(scope))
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
        names = ", ".join(f"{one.owner_id} until {one.ends_at}"
                          for one in held) or "a holder this launcher cannot name"
        raise RunRefused(
            ifc.LEASE_HELD,
            f"the tree is leased by {names}; a child of that run may still live, "
            f"so this run waits", started=False) from None


def _kill_tree(pid):
    """End a child this launcher started, with its descendants (B6)."""
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))],
                       capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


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
            # crlf in argv is the same text: a Windows caller may hand it over
            plain = element.replace("\r\n", "\n").replace("\r", "\n")
            if len(body.strip()) >= 40 and body.strip() in plain:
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
          store=None, child_log=None):
    """Gate, lease, brief, child, record, release. Returns the run's report."""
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
    tree_path = _tree(tree)
    out_path = _out(out)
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
        try:
            document, relay_id = brief_mod.render(
                brief_text, session_id=session_id, output_file=output_file,
                limits=limits or {})
        except brief_mod.BriefRefused as exc:
            raise _refused(exc) from None
        brief_path = out_path / f"brief-{relay_id}.md"
    argv_list = _child_argv(document, brief_path, argv)
    try:
        gate_report = launch_gate.require_launch(cfg, lock=lock,
                                                 observed=observed,
                                                 environ=environ)
    except launch_gate.LaunchRefused as exc:
        raise RunRefused(exc.code, exc.detail,
                         report={"gate": exc.report,
                                 "problems": exc.problems}) from None
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = open(log_path, "ab")
    except OSError as exc:
        raise RunRefused("child_log_unwritable",
                         f"{log_path}: {type(exc).__name__}: {exc}") from None

    # -- the lease, then one try/finally for everything it holds --
    owns_store = store is None
    scope_key = str(tree_path)
    report = {"kind": kind, "owner": owner, "tree": scope_key,
              "scope": scope_key, "control_db": str(db_path), "target": target,
              "child_log": str(log_path), "gate": gate_report, "lease": None,
              "brief": None, "child": None, "child_exit": None,
              "started": False, "released": False, "overdue": []}
    held = None
    try:
        if owns_store:
            try:
                held = lease_store.LeaseStore(db_path, create=True)
            except schema.SchemaRefused as exc:
                raise RunRefused(
                    "store_refused",
                    f"{db_path}: {exc.code}: {exc.detail}") from None
            except (OSError, ValueError) as exc:
                raise RunRefused(
                    "store_refused",
                    f"{db_path}: {type(exc).__name__}: {exc}") from None
        else:
            held = store
        try:
            lease = _acquire(held, kind, scope_key, owner, ttl_seconds)
        except ifc.InterfaceRefused as exc:
            raise RunRefused(exc.code, exc.detail,
                             report={"gate": gate_report,
                                     "scope": scope_key}) from None
        except RunRefused as exc:
            exc.report.update({"gate": gate_report, "scope": scope_key})
            raise
        report["lease"] = {"id": lease.lease_id, "kind": lease.kind,
                           "scope": lease.scope, "ends_at": lease.ends_at}
        started = False
        try:
            if brief_text is not None:
                written = brief_mod.write(brief_text, out_path,
                                          session_id=session_id,
                                          output_file=output_file,
                                          limits=limits or {})
                report["brief"] = written.as_dict()
            try:
                child = subprocess.Popen(argv_list, cwd=str(tree_path),
                                         stdout=log_handle, stderr=log_handle)
            finally:
                log_handle.close()
            started = True
            report["started"] = True
            identity = ifc.ProcessIdentity(child.pid,
                                           ifc.process_creation_time(child.pid))
            try:
                held.add_process(lease.lease_id, identity, role=ROLE)
            except BaseException as exc:              # noqa: BLE001
                _kill_tree(child.pid)
                child.wait()
                outcome = _release_lease(held, lease)
                raise RunRefused(
                    "child_unrecorded",
                    f"the child (pid {child.pid}) could not be recorded in the "
                    f"lease ({type(exc).__name__}: {exc}); it was ended with its "
                    f"tree and the lease is given back"
                    + ("" if outcome is None else
                       f" (the release itself refused {outcome[0]})"),
                    started=True,
                    report={"lease": report["lease"]}) from None
            report["child"] = {"pid": identity.pid,
                               "created_at": identity.created_at, "role": ROLE}
            waited = child.wait()
        except (RunRefused, brief_mod.BriefRefused, launch_gate.LaunchRefused):
            if not started:
                _release_quietly(held, lease, "the run refused before the spawn")
            raise
        except OSError as exc:
            if not started:
                _release_quietly(held, lease, "the child could not be started")
            raise RunRefused("spawn_failed", f"{type(exc).__name__}: {exc}",
                             started=started) from None
        except Exception as exc:                      # noqa: BLE001
            if not started:
                _release_quietly(held, lease, "the run failed before the spawn")
                raise RunRefused(
                    "run_setup_failed",
                    f"{type(exc).__name__}: {exc}; nothing started and the lease "
                    f"is given back", started=False) from None
            raise RunRefused("run_interrupted", f"{type(exc).__name__}: {exc}",
                             started=True,
                             report={"lease": report["lease"]}) from None
        report["child_exit"] = waited
        outcome = _release_lease(held, lease)
        if outcome is None:
            report["released"] = True
        else:
            report["release_refused"] = outcome[0]
            report["release_detail"] = outcome[1]
        try:
            report["overdue"] = held.overdue()
            report["held"] = [one.lease_id for one in held.held(scope=scope_key)]
        except (ifc.InterfaceRefused, OSError):
            report["overdue"] = []
            report["held"] = []
    finally:
        try:
            log_handle.close()
        except Exception:                              # noqa: BLE001
            pass
        if owns_store and held is not None:
            try:
                held.close()
            except Exception:                          # noqa: BLE001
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


def status(db, now=None):
    """Held leases and the page rows the store reports (STO-2's fact, not delivery)."""
    path = Path(db).resolve()
    store = lease_store.LeaseStore(path)
    try:
        held = store.held()
        rows = store.overdue(now=now) if now else store.overdue()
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
                     f"overdue_seconds={row['overdue_seconds']}")
    return lines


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
    runner.add_argument("--observed", default=None)
    runner.add_argument("--lock", default=None)
    runner.add_argument("--child-log", default=None)
    runner.add_argument("--json", action="store_true")
    runner.add_argument("child", nargs=argparse.REMAINDER,
                        help="-- <argv...>")
    viewer = verbs.add_parser("status", help="held leases and page rows")
    viewer.add_argument("--db", required=True)
    viewer.add_argument("--now", default=None)
    viewer.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] if given is None else list(given))

    if args.verb == "status":
        try:
            report = status(args.db, now=args.now)
        except (ifc.InterfaceRefused, schema.SchemaRefused, OSError,
                ValueError) as exc:
            print(json.dumps({"ok": False,
                              "code": getattr(exc, "code", "store_refused"),
                              "detail": str(exc)}, indent=2))
            return EXIT_REFUSED
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            for one in report["held"]:
                print(f"held {one['id']} {one['kind']} {one['scope']}")
            for row in report["overdue"]:
                print(f"PAGE {row['page']} {row['lease_id']} "
                      f"overdue_seconds={row['overdue_seconds']}")
        return EXIT_PAGE if report["overdue"] else EXIT_OK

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
                raise RunRefused(
                    "brief_unreadable",
                    f"{args.brief_file}: {type(exc).__name__}: {exc}") from None
        observed = launch_gate.readings(args.observed) if args.observed else None
        report = start(argv, kind=args.kind, owner=args.owner,
                       ttl_seconds=args.ttl_seconds, config=args.config,
                       db=args.db, tree=args.tree, out=args.out,
                       brief_text=brief_text, session_id=args.session_id,
                       output_file=args.output, limits=limits,
                       target=args.target, observed=observed, lock=args.lock,
                       child_log=args.child_log)
    except RunRefused as exc:
        payload = {"ok": False, "code": exc.code, "started": exc.started,
                   "detail": exc.detail, "report": exc.report}
        print(json.dumps(payload, indent=2))
        return EXIT_STARTED_FAILED if exc.started else EXIT_REFUSED
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("\n".join(_report_lines(report)))
    return report["launcher_exit"]


if __name__ == "__main__":
    sys.exit(main())
