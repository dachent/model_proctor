#!/usr/bin/env python3
"""run_lease — the shipped launcher: gate, lease, brief, child (STO-2, RUN-1).

One run of this harness is one process tree, and the order here is the rule:

  1. **the gate**, `packages/arguspilot/launch_gate.require_launch` — the lock
     against this machine, every enabled surface's producer, every named
     credential (RUN-1). A refusal returns exit 4 and nothing has started;
  2. **the lease**, `core/lease_store.LeaseStore.acquire` on `control.db`,
     taken **before the first process**. The scope is the run's **tree**: a full
     run and a targeted run of one tree share the key (`run:<path>`,
     `core/state_schema.py:657`), so the schema's one-holder index refuses the
     second — the refusal is the store's, not a check made here;
  3. **the brief**, `packages/arguspilot/brief.write`, delivered as a **file**
     whose path replaces the `{brief}` element of the argv (RUN-2). An argv
     that carries the brief's own text is refused: that is `argument` delivery
     by another name;
  4. **the child**, spawned by `brief.argv` (so a batch target or an element at
     the 8191-character window is refused before any spawn) and recorded in the
     lease by one `add_process` call per process, with its pid **and** creation
     time (4.3a item 6: a reused number is another process);
  5. **release by the owner** when the child exits, and the run's own exit code.

**A run that dies leaves its lease to the lease rules.** There is no `atexit`
hook, no signal handler and no sweeper in this module: a killed launcher leaves
a held lease, which `status` reports as a page row once its end time has passed
and which `reclaim`/`release_overdue` end under the store's own rules. A second
cleanup path would be a second authority over one lease.

CLI:
  python packages/arguspilot/run_lease.py start --kind suite|ab --owner ID
      [--config PATH] [--db PATH] [--tree DIR] [--scope TEXT] [--ttl-seconds N]
      [--target ITEM] [--out DIR] [--brief-file PATH] [--session-id ID]
      [--output FILE] (--limit NAME=VALUE)... [--json] -- <argv...>
  python packages/arguspilot/run_lease.py status [--db PATH] [--now UTC] [--json]

Exit: 0 the child exited 0 and the lease was released; 4 refused, nothing
started (the code says why); otherwise the child's own exit code. `status`
exits 1 when it prints a page row and 0 when it prints none.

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
import interfaces as ifc  # noqa: E402
import launch_gate  # noqa: E402
import lease_store  # noqa: E402
import paths  # noqa: E402
import state_schema as schema  # noqa: E402

# The controls this module ships, read by core/control_registry.py.
CONTROLS = ("ctl-sto-2-run-lease", "ctl-sto-2-run-exit")
KINDS = ("suite", "ab")
EXIT_OK = 0
EXIT_REFUSED = 4
EXIT_PAGE = 1
ROLE = "worker"


class RunRefused(RuntimeError):
    """The launcher refused; no child of this run was started, or was stopped."""

    def __init__(self, code, detail=None, report=None):
        self.code = code
        self.detail = detail or ""
        self.report = dict(report or {})
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


def store_path(config=None, db=None, environ=None):
    """`--db`, else the config's store name under the harness state root."""
    if db:
        return Path(db)
    name = (config.control_db_name()
            if isinstance(config, launch_gate.LaunchConfig) else None)
    if not name:
        raise RunRefused("store_not_named",
                         "no --db and the launch config names no control_db")
    return Path(paths.get("state", environ)) / name


def scope_of(tree, scope=None):
    """The scope key a run takes: the caller's scope, else the run's tree."""
    if scope:
        return str(scope)
    return str(Path(tree).resolve())


def _refused(exc, report=None):
    return RunRefused(exc.code, exc.detail, report)


def _release_quietly(held, lease_id, owner, reason):
    """Give the lease back on a path that is already refusing.

    A store that refuses here must not hide the refusal that sent us down this
    path: the lease then stays held and the lease rules end it.
    """
    try:
        held.release(lease_id, owner, reason=reason)
    except ifc.InterfaceRefused:
        pass


def _brief_from(text, out, session_id, output_file, limits):
    """The brief, written into the run's own output folder."""
    if out is None:
        raise RunRefused("brief_folder_missing",
                         "a brief needs --out: the run's own folder")
    try:
        return brief_mod.write(text, out, session_id=session_id,
                               output_file=output_file, limits=limits)
    except brief_mod.BriefRefused as exc:
        raise _refused(exc) from None


def start(argv, *, kind, owner, config=None, db=None, tree=None, scope=None,
          ttl_seconds=0, out=None, brief_text=None, session_id=None,
          output_file=None, limits=None, target=None, observed=None, lock=None,
          environ=None, store=None):
    """Gate, lease, brief, child, record, release. Returns the run's report."""
    if kind not in KINDS:
        raise RunRefused("run_kind_refused", f"{kind!r} is not one of {list(KINDS)}")
    if not argv:
        raise RunRefused("argv_target_missing", "the run names no child")
    tree_path = Path(tree or os.getcwd()).resolve()
    try:
        launch_report = launch_gate.require_launch(config, lock=lock,
                                                   observed=observed,
                                                   environ=environ)
    except launch_gate.LaunchRefused as exc:
        raise RunRefused(exc.code, exc.detail, {"gate": exc.report,
                                                "problems": exc.problems}) from None

    cfg = config if isinstance(config, launch_gate.LaunchConfig) else (
        launch_gate.load_config(config))
    path = store_path(cfg, db, environ)
    scope_key = scope_of(tree_path, scope)
    report = {"kind": kind, "owner": owner, "tree": str(tree_path),
              "scope": scope_key, "control_db": str(path), "target": target,
              "gate": launch_report, "lease": None, "brief": None, "child": None,
              "exit_code": None, "released": False, "overdue": []}
    held = store or lease_store.LeaseStore(path, create=True)
    owns_store = store is None

    try:
        lease = held.acquire(kind, scope_key, owner, ttl_seconds=ttl_seconds)
    except ifc.InterfaceRefused as exc:
        if owns_store:
            held.close()
        raise RunRefused(exc.code, exc.detail, {"gate": launch_report,
                                                "scope": scope_key}) from None
    report["lease"] = {"id": lease.lease_id, "kind": lease.kind, "scope": lease.scope,
                       "ends_at": lease.ends_at}

    written = None
    if brief_text is not None:
        try:
            written = _brief_from(brief_text, out, session_id, output_file, limits)
        except RunRefused:
            _release_quietly(held, lease.lease_id, owner, "brief refused")
            if owns_store:
                held.close()
            raise
    if written is not None:
        report["brief"] = written.as_dict()

    try:
        argv_list = _child_argv(written, argv)
    except RunRefused:
        _release_quietly(held, lease.lease_id, owner, "argv refused")
        if owns_store:
            held.close()
        raise

    try:
        child = subprocess.Popen(argv_list, cwd=str(tree_path))
    except OSError as exc:
        _release_quietly(held, lease.lease_id, owner,
                         f"spawn failed: {type(exc).__name__}")
        if owns_store:
            held.close()
        raise RunRefused("spawn_failed", f"{type(exc).__name__}: {exc}",
                         {"lease": report["lease"]}) from None
    identity = ifc.ProcessIdentity(child.pid, ifc.process_creation_time(child.pid))
    try:
        held.add_process(lease.lease_id, identity, role=ROLE)
    except ifc.InterfaceRefused as exc:
        # A child the lease cannot name is a child nobody can reclaim: end it.
        child.kill()
        child.wait()
        _release_quietly(held, lease.lease_id, owner,
                         f"unrecorded child: {exc.code}")
        if owns_store:
            held.close()
        raise RunRefused(exc.code, f"the child could not be recorded: {exc.detail}",
                         {"lease": report["lease"]}) from None
    report["child"] = {"pid": identity.pid, "created_at": identity.created_at,
                       "role": ROLE}
    code = child.wait()
    report["exit_code"] = code

    try:
        held.release(lease.lease_id, owner, reason=f"child exited {code}")
        report["released"] = True
    except ifc.InterfaceRefused as exc:
        report["release_refused"] = exc.code
    try:
        report["overdue"] = held.overdue()
        report["held"] = [one.lease_id for one in held.held(scope=scope_key)]
    finally:
        if owns_store:
            held.close()
    report["ok"] = code == 0 and report["released"]
    report["code"] = None if report["ok"] else (
        "run_failed" if code != 0 else "lease_not_released")
    return report


def _child_argv(written, argv):
    """The argv with `{brief}` and `{python}` replaced, then validated."""
    pieces = [str(one) for one in argv]
    pieces = [sys.executable if one == "{python}" else one for one in pieces]
    if not pieces or pieces[0].startswith("-"):
        raise RunRefused(
            "argv_target_missing",
            f"the run's argv starts with {pieces[0]!r}, which is not a program; "
            "a launcher option that follows `--` is a mistake, not a target"
            if pieces else "the run names no child")
    if written is not None:
        try:
            parts = brief_mod.read(written.path)
        except brief_mod.BriefRefused as exc:
            raise _refused(exc) from None
        document = written.path.read_text(encoding="utf-8-sig").strip()
        body = (parts.get("body") or "").strip()
        for element in pieces:
            if (document and document in element) or (body and body in element):
                raise RunRefused(
                    "argument_delivery_refused",
                    "the argv carries the brief's own text; the brief travels "
                    "as its file (a {brief} element), never on the command line")
        if "{brief}" not in pieces:
            raise RunRefused(
                "brief_not_named",
                "a brief was written but the argv carries no {brief} element, "
                "so the child would never read it")
        pieces = [str(written.path) if one == "{brief}" else one
                  for one in pieces]
    try:
        return brief_mod.argv(pieces[0], pieces[1:])
    except brief_mod.BriefRefused as exc:
        raise _refused(exc) from None


def status(db, now=None):
    """Held leases and the page rows the store reports (STO-2's fact, not delivery)."""
    store = lease_store.LeaseStore(db)
    try:
        held = store.held()
        rows = store.overdue(now=now) if now else store.overdue()
        return {"ok": not rows,
                "held": [{"id": one.lease_id, "kind": one.kind, "scope": one.scope,
                          "owner_id": one.owner_id, "ends_at": one.ends_at,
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
    lines.append(f"child exited {report['exit_code']}; released "
                 f"{report['released']}")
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
    runner.add_argument("--config", default=None)
    runner.add_argument("--db", default=None)
    runner.add_argument("--tree", default=None)
    runner.add_argument("--scope", default=None)
    runner.add_argument("--ttl-seconds", type=int, default=0)
    runner.add_argument("--target", default=None,
                        help="what a targeted run works on; it never moves the scope")
    runner.add_argument("--out", default=None)
    runner.add_argument("--brief-file", default=None)
    runner.add_argument("--session-id", default=None)
    runner.add_argument("--output", default=None)
    runner.add_argument("--limit", action="append", default=[])
    runner.add_argument("--observed", default=None)
    runner.add_argument("--lock", default=None)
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
        except (ifc.InterfaceRefused, schema.SchemaRefused) as exc:
            print(json.dumps({"ok": False, "code": getattr(exc, "code", "store_refused"),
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
    brief_text = None
    if args.brief_file:
        brief_text = Path(args.brief_file).read_text(encoding="utf-8-sig")
    observed = None
    if args.observed:
        observed = json.loads(Path(args.observed).read_text(encoding="utf-8"))
    try:
        report = start(argv, kind=args.kind, owner=args.owner,
                       config=args.config, db=args.db, tree=args.tree,
                       scope=args.scope, ttl_seconds=args.ttl_seconds,
                       out=args.out, brief_text=brief_text,
                       session_id=args.session_id, output_file=args.output,
                       limits=limits, target=args.target, observed=observed,
                       lock=args.lock)
    except (RunRefused, launch_gate.LaunchRefused) as exc:
        payload = {"ok": False, "code": exc.code, "detail": exc.detail,
                   "report": getattr(exc, "report", {})}
        print(json.dumps(payload, indent=2))
        return EXIT_REFUSED
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("\n".join(_report_lines(report)))
    return report["exit_code"] or EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
