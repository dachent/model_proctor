#!/usr/bin/env python3
"""launch_gate — the launcher's first gate, before any process starts (RUN-1).

RUN-1 is one sentence with two halves: "launch only after codified preflight;
config fails on surface without producer". This module is the only caller of
`core/preflight.py` outside its own CLI, and it answers both halves in one
refusal, in this order:

  1. the launch config  (`packages/arguspilot/launch.json`, read through
     `core/gate_base.py`, so an empty, missing, unreadable or wrongly shaped
     file is `launch_config_refused` and never reads as "no surfaces");
  2. `versions.lock.json` against this machine — `preflight.load_lock`,
     `observe_all`/a readings file, `check` — and a mismatch is
     `preflight_refused` with **every** problem named (exit 4, the code
     `core/preflight.py` already documents);
  3. every **enabled** surface must have its producer on disk, resolved against
     the config's own folder: an enabled surface whose producer is absent or
     unnamed is `surface_without_producer`, and the refusal names the surface
     and the path it looked for (RQ1-46 shape, 5 #57);
  4. every **named credential** must be set in the environment: the config
     carries environment variable *names*, never values, and a name whose
     variable is absent or blank is `credential_missing` (5 #43). A value is
     never printed, logged or returned; the report carries the name only.

Nothing in this module starts a process, opens a store or writes a file: the
gate is a precondition, and `packages/arguspilot/run_lease.py` calls it before
it takes a lease or spawns a worker.

The shipped config enables the two surfaces this repository can produce today
(`core/preflight.py` and `core/lease_store.py`) and names no credential, so an
ordinary checkout passes its own gate; a project's config is where a surface is
switched on and a credential named.

CLI:
  python packages/arguspilot/launch_gate.py [--config PATH] [--lock PATH]
      [--repo PATH] [--json]
Exit 0 = every check passed; 4 = refused, nothing started (the report carries
the code and every problem); 2 = bad usage. The readings are always the
machine's (`require_launch(observed=...)` is the test seam, r49).

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import re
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

import gate_base  # noqa: E402
import hooks_check  # noqa: E402
import preflight  # noqa: E402

SCHEMA = "bvh.launch/1"
CONFIG_NAME = "launch.json"
# The controls this module ships, read by core/control_registry.py.
CONTROLS = ("ctl-run-1-launch-gate", "ctl-run-1-surface-without-producer")
EXIT_OK = 0
EXIT_REFUSED = 4
EXIT_USAGE = 2
KNOWN_KEYS = ("schema", "lock", "control_db", "credentials", "surfaces")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class LaunchRefused(RuntimeError):
    """The launcher's gate refused, so no process was started."""

    def __init__(self, code, detail=None, problems=None, report=None):
        self.code = code
        self.detail = detail or ""
        self.problems = list(problems or ())
        self.report = dict(report or {})
        parts = [code]
        if self.detail:
            parts.append(self.detail)
        parts.extend(self.problems)
        super().__init__(": ".join(parts))


class LaunchConfig:
    """One validated launch config, with paths resolved against its folder."""

    def __init__(self, path, data):
        self.path = Path(path)
        self.folder = self.path.resolve().parent
        self.lock = data.get("lock")
        self.control_db = data.get("control_db")
        self.credentials = dict(data.get("credentials") or {})
        self.surfaces = dict(data.get("surfaces") or {})

    def resolve(self, value):
        """A config-relative path: absolute stays as given, relative to the folder."""
        path = Path(value)
        return path if path.is_absolute() else self.folder / path

    def lock_path(self):
        return self.resolve(self.lock) if self.lock else None

    def control_db_name(self):
        """The store's file name; `run_lease` puts it under the harness state root."""
        return self.control_db

    def as_dict(self):
        return {"path": str(self.path), "lock": self.lock,
                "control_db": self.control_db,
                "credentials": sorted(self.credentials),
                "surfaces": sorted(self.surfaces)}


def _shape_problems(data):
    """Every reason the document is not a launch config, as named problems."""
    problems = []
    if data.get("schema") != SCHEMA:
        problems.append(f"schema is {data.get('schema')!r}, expected {SCHEMA!r}")
    unknown = sorted(set(data) - set(KNOWN_KEYS))
    if unknown:
        problems.append(f"unknown key(s) {unknown}")
    for key in ("lock", "control_db"):
        if key in data and not isinstance(data[key], str):
            problems.append(f"{key} must be a string")
    credentials = data.get("credentials", {})
    if not isinstance(credentials, dict):
        problems.append("credentials must be an object of name -> environment variable")
        credentials = {}
    for name, variable in sorted(credentials.items()):
        # A value here would be a secret in a committed file; only a name is allowed.
        if not isinstance(variable, str) or not ENV_NAME.match(variable):
            problems.append(f"credential {name!r} does not name an environment "
                            f"variable (a config carries the name, never the value)")
    surfaces = data.get("surfaces", {})
    if not isinstance(surfaces, dict):
        problems.append("surfaces must be an object")
        surfaces = {}
    for name, spec in sorted(surfaces.items()):
        if not isinstance(spec, dict):
            problems.append(f"surface {name!r} must be an object")
            continue
        if not isinstance(spec.get("enabled"), bool):
            problems.append(f"surface {name!r} needs enabled: true or false")
        if "producer" in spec and not isinstance(spec["producer"], str):
            problems.append(f"surface {name!r} producer must be a string")
        extra = sorted(set(spec) - {"enabled", "producer"})
        if extra:
            problems.append(f"surface {name!r} has unknown key(s) {extra}")
    return problems


def load_config(path=None):
    """Read and validate one launch config; a bad one refuses, never defaults."""
    target = Path(path) if path is not None else _HERE / CONFIG_NAME
    source = gate_base.Source("launch", str(target), kind="json-object")
    try:
        data = gate_base.read_required([source]).value("launch")
    except gate_base.InputRefused as exc:
        raise LaunchRefused(
            "launch_config_refused",
            f"{target}: {exc.code}: {exc.detail}") from None
    problems = _shape_problems(data)
    if problems:
        raise LaunchRefused("launch_config_refused", str(target), problems)
    return LaunchConfig(target, data)


def surface_problems(config):
    """(code, detail) for every enabled surface whose producer is not on disk."""
    problems = []
    for name in sorted(config.surfaces):
        spec = config.surfaces[name]
        if not spec.get("enabled"):
            continue
        producer = spec.get("producer") or ""
        if not producer:
            problems.append(("surface_without_producer",
                             f"surface {name!r} is enabled and names no producer"))
            continue
        target = config.resolve(producer)
        if not target.is_file():
            problems.append(("surface_without_producer",
                             f"surface {name!r} is enabled and its producer "
                             f"{target} does not exist"))
    return problems


def credential_problems(config, environ=None):
    """(code, detail) for every named credential whose variable is not set."""
    env = os.environ if environ is None else environ
    problems = []
    for name in sorted(config.credentials):
        variable = config.credentials[name]
        value = env.get(variable)
        if value is None or not str(value).strip():
            problems.append(("credential_missing",
                             f"credential {name!r} is not set: {variable} is "
                             f"absent or empty"))
    return problems


def _report(config, lock_path, components, surfaces, credentials):
    return {"config": str(config.path),
            "lock": str(lock_path),
            "components": list(components),
            "surfaces": surfaces,
            "credentials": list(credentials)}


def _hooks(repo, report):
    """CTL-4 at a start: the tree's hooks, and the probe made on exactly them.

    A tree that is not a repository has no hook that could be inert, so that
    answer is recorded and the launch goes on (`hooks_check.NO_REPOSITORY`);
    every other code — unset, missing, empty, unreadable — is a refusal.

    A hook that is installed is not yet a hook that refuses, so the launch makes
    the record itself when there is none or it no longer names these hooks and
    this gate: the owner types nothing. A launch is no push, so nothing recurses;
    two launches at once both probe and the last atomic write wins, each record
    meaning the same thing. The pre-push path only ever reads it. The launch
    refuses when the probe itself fails, naming the probe's own code.
    """
    if repo is None:
        # 22e: no repository named is a refusal with its own code, never a pass.
        raise LaunchRefused("hooks_refused", "no repository",
                            ["repo_not_named: the launch was given no repository "
                             "to check the hook in; name it (--repo, or the "
                             "folder the command stands in)"], report)
    try:
        hook = hooks_check.check(str(repo), hook="pre-push")
    except hooks_check.HookRefused as exc:
        raise LaunchRefused("hooks_refused", str(repo),
                            ["%s: %s" % (exc.code, exc.detail or exc.code)],
                            report) from None
    if hook.code is not None and hook.code not in hooks_check.NO_REPOSITORY:
        raise LaunchRefused("hooks_refused", str(repo),
                            ["%s: %s" % (hook.code, hook.detail or hook.code)],
                            report)
    if hook.code in hooks_check.NO_REPOSITORY:
        # 22e: a folder that is not a repository has no hook that could be
        # proven; a launch there is refused with the code, never passed.
        raise LaunchRefused("hooks_refused", str(repo),
                            ["%s: %s" % (hook.code, hook.detail or hook.code)],
                            report)
    # 41: only the harness's own hook is accepted. The plan asks that the
    # REQUIRED hook is installed and shown refusing; a project's own hook is
    # not ours to prove at every start, and a delegating one proved nothing.
    if not hooks_check.hook_is_shipped(str(repo)):
        raise LaunchRefused(
            "hooks_refused", str(repo),
            ["hook_not_shipped: the hook in force is not the harness's own. Set "
             "core.hooksPath to the harness's .githooks, or copy its pre-push "
             "into yours; a project's own checks belong in its CI. A hook "
             "installed before an update carries the older digest: copy the "
             "shipped file again"], report)
    body, code, detail = hooks_check.record_problem(str(repo))
    made = None
    if body is None:
        try:
            made = hooks_check.record(str(repo))
        except hooks_check.HookRefused as exc:
            raise LaunchRefused(
                "hooks_refused", str(repo),
                ["%s: the probe could not be made (%s: %s)"
                 % (code, exc.code, exc.detail or exc.code)], report) from None
        if made.get("code") is not None:
            # the shipped hook, probed on this tree: its own answer decides
            raise LaunchRefused(
                "hooks_refused", str(repo),
                ["%s: the probe made at this launch did not show the hook "
                 "refusing this tree's gate (%s)"
                 % (made.get("code"), made.get("detail") or "no detail")],
                report)
        body = made
    report_body = hook.as_dict()
    report_body["probe"] = {"fingerprint": body.get("fingerprint"),
                            "at": body.get("at"),
                            "made_by": "this launch" if made is not None
                            else "an earlier probe"}
    return report_body


def _surface_report(config):
    out = {}
    for name in sorted(config.surfaces):
        spec = config.surfaces[name]
        producer = spec.get("producer") or ""
        entry = {"enabled": bool(spec.get("enabled"))}
        if producer:
            target = config.resolve(producer)
            entry.update(producer=producer, path=str(target),
                         exists=target.is_file())
        out[name] = entry
    return out


def require_launch(config=None, lock=None, observed=None, environ=None,
                   repo=None):
    """Every check, in order; returns the report or raises `LaunchRefused`.

    `config` is a path or a `LaunchConfig`; `lock` overrides the config's lock;
    `observed` is a readings mapping (a test or a CI run passes one, an ordinary
    launch probes this machine); `environ` is where the credential names are
    looked up; `repo` is the tree the run will happen in, whose git hooks are
    checked here (CTL-4: "checked at start") — a tree that is not a repository is
    recorded as `unknown`, never read as a pass. Nothing here starts, stops or
    opens anything.
    """
    cfg = config if isinstance(config, LaunchConfig) else load_config(config)
    lock_path = Path(lock) if lock is not None else (
        cfg.lock_path() or preflight.default_lock_path())
    try:
        lock_data = preflight.load_lock(lock_path)
    except preflight.LockRefused as exc:
        raise LaunchRefused("preflight_refused", str(lock_path),
                            exc.problems,
                            _report(cfg, lock_path, preflight.REQUIRED,
                                    _surface_report(cfg), sorted(cfg.credentials))) from None
    readings = observed if observed is not None else preflight.observe_all(environ)
    mismatches = preflight.check(lock_data, readings)
    if mismatches:
        raise LaunchRefused("preflight_refused", str(lock_path), mismatches,
                            _report(cfg, lock_path, preflight.REQUIRED,
                                    _surface_report(cfg), sorted(cfg.credentials)))
    surfaces = _surface_report(cfg)
    report = _report(cfg, lock_path, preflight.REQUIRED, surfaces,
                     sorted(cfg.credentials))
    missing_producers = surface_problems(cfg)
    if missing_producers:
        raise LaunchRefused(missing_producers[0][0],
                            problems=[detail for _, detail in missing_producers],
                            report=report)
    missing_credentials = credential_problems(cfg, environ)
    if missing_credentials:
        raise LaunchRefused(missing_credentials[0][0],
                            problems=[detail for _, detail in missing_credentials],
                            report=report)
    report["hooks"] = _hooks(repo, report)
    if report["hooks"].get("ok") is not True:
        # 22e: nothing downstream may read a launch as a pass when its hook was
        # not proven — the hooks answer must be an explicit True.
        raise LaunchRefused(
            "hooks_refused", str(repo),
            ["%s: the hook was not proven ok at this launch"
             % (report["hooks"].get("code") or "hooks_not_ok",)], report)
    report["ok"] = True
    report["code"] = None
    return report


def readings(path):
    """A readings document, for a caller that holds one (the seam is the function).

    The command does not take it (r49): `require_launch(observed=...)` is where a
    test injects readings, and a caller's file is never a measurement.
    """
    source = gate_base.Source("observed", str(path), kind="json-object")
    try:
        return gate_base.read_required([source]).value("observed")
    except gate_base.InputRefused as exc:
        raise LaunchRefused("observed_unreadable",
                            f"{path}: {exc.code}: {exc.detail}") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Refuse a launch before it starts.")
    parser.add_argument("--config", default=None, help="launch.json to read")
    parser.add_argument("--lock", default=None, help="versions.lock.json to check")
    parser.add_argument("--repo", default=os.getcwd(),
                        help="the tree whose git hooks are checked (CTL-4)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        # r49 (RUN-1#3, RUN-5#1): the command measures this machine; the
        # readings are the function's `observed` argument, never a CLI option.
        report = require_launch(args.config, lock=args.lock, repo=args.repo)
    except LaunchRefused as exc:
        report = dict(exc.report)
        report.update(ok=False, code=exc.code, detail=exc.detail,
                      problems=exc.problems)
    if args.json:
        print(json.dumps(report, indent=2))
    elif report.get("ok"):
        print(f"launch ok: {report['lock']} matches; surfaces "
              f"{', '.join(sorted(report.get('surfaces') or {})) or 'none'}")
    else:
        print(f"launch REFUSED ({report.get('code')}):")
        for problem in report.get("problems") or []:
            print(f"  {problem}")
    return EXIT_OK if report.get("ok") else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
