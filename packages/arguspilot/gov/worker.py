#!/usr/bin/env python3
"""worker — a script worker launched through the delegate wrapper (S7a P5).

RUN-2 (R23): a brief reaches a worker **as a file or an API body, never as a
command-line argument**, and the child process gets an allowlisted environment.
This module is the governor's launch of one worker through
`harnesses/kimi-code/delegate/delegate.py`:

  * the brief is written to `<run_dir>/brief.md` and named to the delegate with
    `--task-file`; the text never enters argv, the record or a log;
  * the environment is the Windows base allowlist (what a Python CLI needs to
    start), the names the seat's own roster allowlists, and the values the
    caller injects for this dispatch -- never a copy of the governor's own
    environment. A credential **value** is written into the child's environment
    and nowhere else: the record holds names and lengths, never a value;
  * a required name that nobody serves refuses the launch before anything
    starts, and the delegate's reply is checked, never assumed (CTL-2: "not run"
    and "unreadable" are not "completed").

The governor does not import the delegate: it starts it as a process, so the
governor loads nothing outside its own release (STO-1 R9, ruling Q3). The base
name list below therefore mirrors the delegate's rather than importing it -- one
copy of a name list, and a test keeps the two from drifting apart.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
for _path in (os.path.join(_REPO, "core"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gate_base  # noqa: E402
import interfaces as ifc  # noqa: E402
import state_schema  # noqa: E402

INTERFACE = "Worker"
BRIEF_NAME = "brief.md"
KILL_GRACE_SECONDS = 60
#: What a Windows CLI needs to start; a name list, no values (mirrors
#: `delegate._WINDOWS_BASE_ALLOWLIST`, which the governor does not import).
BASE_ALLOWLIST = frozenset({
    "SystemRoot", "SystemDrive", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "TEMP", "TMP", "PATH", "PATHEXT", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "windir", "OS", "PUBLIC", "PROGRAMDATA",
    "HOMEDRIVE", "HOMEPATH", "ProgramFiles", "ProgramFiles(x86)",
    "ProgramW6432", "CommonProgramFiles", "CommonProgramFiles(x86)",
    "CommonProgramW6432", "COMSPEC",
})


class WorkerRefused(RuntimeError):
    """A launch this module will not start, or one whose reply is not a reply."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def default_delegate():
    return os.path.join(_REPO, "harnesses", "kimi-code", "delegate", "delegate.py")


def _index(environ):
    """{lower-case name: (the name as the environment spells it, the value)}."""
    return {name.lower(): (name, value) for name, value in (environ or {}).items()}


def child_environment(environ, allowlist=(), injected=None, credentials=()):
    """The delegate's environment: base names, the seat's names, the injection.

    Windows environment names are case-insensitive, so the base list is matched
    that way and each name is taken **as the environment spells it**
    (`SystemRoot`, `windir`, `ProgramFiles` are otherwise dropped and a child
    Python cannot start; review 1, ruling 13).

    A name in `credentials` is one the seat declares as a credential: it reaches
    the child only from `injected` for this launch, and an inherited value of it
    is dropped whatever the allowlist says (ruling 12), in any case.
    """
    index = _index(environ)
    secret = {name.lower() for name in credentials or ()}
    env = {}
    for name in sorted(BASE_ALLOWLIST):
        found = index.get(name.lower())
        if found and found[0].lower() not in secret:
            env[found[0]] = found[1]
    for name in allowlist or ():
        found = index.get(str(name).lower())
        if found and found[0].lower() not in secret:
            env[found[0]] = found[1]
    for name, value in (injected or {}).items():
        if not isinstance(name, str) or not name.strip() or \
                not isinstance(value, str):
            raise WorkerRefused("launch", ifc.ARGUMENT_MISSING,
                                "an injected variable is a name and a text value")
        env[name] = value
    return env


def _absolute(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise WorkerRefused(call, ifc.ARGUMENT_MISSING, "no %s" % name)
    if not os.path.isabs(value):
        raise WorkerRefused(call, ifc.ARGUMENT_MISSING,
                            "%s %r is not an absolute path" % (name, value))
    return value


def scrub(text):
    """A stderr tail with anything that looks like a value hidden."""
    out = []
    for line in (text or "").splitlines():
        lowered = line.lower()
        if "=" in line and any(word in lowered for word in
                               ("token", "key", "secret", "password")):
            out.append(line.split("=", 1)[0] + "=<hidden>")
        else:
            out.append(line)
    return " / ".join(out[-6:])[:600]


def write_brief(brief, run_dir):
    """(`<run_dir>/brief.md`, its sha256, its size in bytes); nothing else."""
    if not isinstance(brief, str) or not brief.strip():
        raise WorkerRefused("write_brief", ifc.ARGUMENT_MISSING, "no brief")
    folder = Path(_absolute(run_dir, "write_brief", "the run folder"))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / BRIEF_NAME
    data = brief.encode("utf-8")
    if not data.endswith(b"\n"):
        data += b"\n"
    path.write_bytes(data)
    return str(path), hashlib.sha256(data).hexdigest(), len(data)


def envelope(stdout):
    """The delegate's envelope from its last line, or None when there is none.

    A status outside the closed list refuses by name; a body that is not a reply
    at all returns None, so the caller can add the child's own stderr.
    """
    lines = [line for line in gate_base.lines_of(stdout) if line.strip()]
    if not lines:
        return None
    try:
        body = json.loads(lines[-1])
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    status = body.get("status")
    if status not in state_schema.ENVELOPE_STATUSES:
        raise WorkerRefused("envelope", ifc.CHECK_REFUSED,
                            "the delegate reported %r, which is not one of %s"
                            % (status, list(state_schema.ENVELOPE_STATUSES)))
    return body


def launch(brief, *, agent, workspace, run_dir, delegate=None, python=None,
           environ=None, injected=None, allowlist=(), required=(),
           credentials=(), timeout=600.0):
    """Write the brief, start the delegate, check its reply; return the record.

    The record holds what was passed (names, path, hashes, status) and never the
    brief's text or a credential value.
    """
    agent = agent if isinstance(agent, str) and agent.strip() else None
    if agent is None:
        raise WorkerRefused("launch", ifc.ARGUMENT_MISSING, "no seat name")
    workspace = _absolute(workspace, "launch", "the workspace")
    run_dir = _absolute(run_dir, "launch", "the run folder")
    delegate = _absolute(delegate or default_delegate(), "launch", "the delegate")
    if not os.path.isfile(delegate):
        raise WorkerRefused("launch", ifc.ARGUMENT_MISSING,
                            "the delegate is not a file: %s" % (delegate,))
    python = python or sys.executable
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) \
            or timeout <= 0:
        raise WorkerRefused("launch", ifc.ARGUMENT_MISSING,
                            "the timeout is a positive number of seconds")
    for label, names in (("the allowlist", allowlist), ("required", required),
                         ("credentials", credentials)):
        if isinstance(names, (str, bytes)) or not isinstance(names, (list, tuple)):
            raise WorkerRefused("launch", ifc.ARGUMENT_MISSING,
                                "%s is a list of variable names, not %r"
                                % (label, type(names).__name__))
    env = child_environment(os.environ if environ is None else environ,
                            allowlist, injected, credentials)
    # a required name must come from THIS launch's injection: an inherited value
    # never satisfies it, whoever forgot to declare it a credential (P6)
    injected_names = {str(name).lower() for name in (injected or {})}
    missing = [name for name in required or ()
               if name.lower() not in injected_names]
    if missing:
        raise WorkerRefused(
            "launch", ifc.CHECK_REFUSED,
            "no value is served for %s: the seat's credential is injected by "
            "the launcher from its profile, never inherited (GOV-5)"
            % (", ".join(missing),))

    path, digest, size = write_brief(brief, run_dir)
    import py_start
    argv = py_start.start(python, delegate,
                          ["--workspace", workspace, "--agent", str(agent),
                           "--task-file", path,
                           "--timeout", "%g" % float(timeout)],
                          root=py_start.tree_root(__file__))
    record = {"state": "failed", "agent": agent, "workspace": workspace,
              "argv": list(argv), "env_names": sorted(env),
              "required": list(required or ()),
              "brief": {"path": path, "sha256": digest, "bytes": size},
              "delegate": delegate}
    started = time.perf_counter()
    try:
        run = subprocess.run(argv, cwd=workspace, env=env, text=True,
                             capture_output=True,
                             timeout=float(timeout) + KILL_GRACE_SECONDS)
    except OSError as exc:
        raise WorkerRefused("launch", ifc.CHECK_REFUSED,
                            "the delegate could not start (%s)"
                            % (type(exc).__name__,)) from None
    except subprocess.TimeoutExpired:
        raise WorkerRefused(
            "launch", ifc.CHECK_REFUSED,
            "the delegate did not exit within %g s (the delegate's own cap is "
            "%g s); it was killed" % (float(timeout) + KILL_GRACE_SECONDS,
                                      float(timeout))) from None
    record["duration_s"] = round(time.perf_counter() - started, 3)
    body = envelope(run.stdout)
    if body is None:
        # the child's own words, cut and scrubbed: a silent refusal is unreadable
        raise WorkerRefused(
            "launch", ifc.CHECK_REFUSED,
            "the delegate printed no reply this module can read: %s"
            % (scrub(run.stderr) or "no stderr",))
    record["status"] = body.get("status")
    code = body.get("child_exit_code", run.returncode)
    record["child_exit_code"] = code
    record["state"] = ("completed"
                       if record["status"] == "completed" and code in (0, None)
                       else "failed")
    return record


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(
        prog="gov.worker",
        description="launch one script worker through the delegate wrapper")
    parser.add_argument("--brief-file", required=True,
                        help="a UTF-8 file holding the brief; the text never "
                             "travels in argv (RUN-2 R23)")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--timeout", type=float, default=600.0)
    args = parser.parse_args(argv)
    try:
        brief = Path(args.brief_file).read_text(encoding="utf-8")
        record = launch(brief, agent=args.agent, workspace=args.workspace,
                        run_dir=args.run_dir, timeout=args.timeout)
    except WorkerRefused as exc:
        print(json.dumps({"state": "refused", "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 2
    print(json.dumps(record, sort_keys=True))
    return 0 if record["state"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
