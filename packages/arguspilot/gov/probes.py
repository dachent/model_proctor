#!/usr/bin/env python3
"""probes — the local channels probed with their three statements (S7a P6).

The channels that did not exist at S0 are probed here (plan 3.1, R20/R21): a
write to `state\\`, to `custody\\`, to `gov\\`, and **a stop of the governor**.
Each records the three statements separately -- what a one-word verdict hides:

  * **refused** -- the operation was attempted and Windows rejected this caller
    (or it succeeded, which is recorded as `not_refused`, never rounded to a
    refusal);
  * **deviation observable** -- named per channel: what a change outside the
    procedure would leave behind;
  * **attributable** -- only where the acting credential is not the owner's; under
    one login it is `no`, and the record says so instead of claiming a control.

A control is **enforced** only on a channel that is `refused` and only for the
operation probed. An inconclusive probe is `unknown`, and an `unknown` or a
`possible` channel is printed as not enforced -- a channel printed enforced while
it is UNKNOWN is the failure this module exists to prevent (AC28).

**A stop of the governor.** Under one login the governor is the same principal as
the agent, so the honest probe is: start a process of this login and check
whether this login can terminate it. It is the same Windows operation a stop of
the governor is (a handle with PROCESS_TERMINATE), it kills only a process the
probe itself started, and its outcome goes into the record with the task's own
restart setting beside it: the scheduled task restarts the governor **either
way** (AC3), so a possible stop is a detection, not a hole.

The scheduled task is a definition built by `gov/install.py`; nothing here
registers one.

Stdlib only, Python 3.10.
"""
import ctypes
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

import interfaces as ifc  # noqa: E402
import paths as paths_module  # noqa: E402
import py_start as _py_start  # noqa: E402

INTERFACE = "Probes"
CHANNELS = ("state", "custody", "gov", "governor_stop")
#: The channels a LANE can reach (plan 3.1: every transport it can reach, from
#: its own context). They are not probed from the governor: its adapters and its
#: credential say nothing about a lane, and a mutating call against a live
#: platform is not a probe. Printed UNKNOWN with their reason until the live leg
#: has run on the test repository.
REMOTE_CHANNELS = ("push", "tracker_transition", "spool_write",
                   "mutating_verb", "session_prompt")
REMOTE_UNMEASURED = "needs the test repository"
STATEMENTS = ("refused", "deviation_observable", "attributable")
#: What a change outside the procedure leaves behind, per channel (3.1).
DEVIATION = {
    "state": ("the ledger's chain head and the snapshot are compared with the "
              "rows they name; a rewritten anchored prefix shows at the next "
              "anchor read-back"),
    "custody": ("a custody file shows a change only when its hash is re-read "
                "against its ledger row"),
    "gov": ("each tick compares the installed release files with the manifest; "
            "a changed file stops dispatch and pages"),
    "governor_stop": ("the governor's heartbeat stops and the off-machine "
                      "dead-man pages after 15 minutes (GOV-1)"),
}
ATTRIBUTION = ("no: the owner, the governor and the agents share this login, so "
               "the record does not tell them apart")
PROCESS_TERMINATE = 0x0001


class ProbeRefused(RuntimeError):
    """A probe this module will not run, or a record it will not write."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _stamp(at=None):
    if at is not None and str(at).strip():
        return str(at)
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def current_principal():
    """The login the record names: `<domain>\\<user>`, as Windows spells it."""
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not user:
        import getpass
        user = getpass.getuser()
    return "%s\\%s" % (domain, user) if domain else user


def classify(outcome, channel, *, target=None, method=None, read_back=None,
             detail="", principal=None, at=None):
    """One channel record: the outcome, the three statements, and `enforced`.

    `enforced` is derived from the outcome and from nothing else: a permission
    list or an applied ACE never makes it true.
    """
    if channel not in CHANNELS:
        raise ProbeRefused("classify", ifc.ARGUMENT_MISSING,
                           "no channel %r; known: %s" % (channel, CHANNELS))
    if outcome not in ("refused", "possible", "unknown"):
        raise ProbeRefused("classify", ifc.ARGUMENT_MISSING,
                           "an outcome is refused, possible or unknown, not %r"
                           % (outcome,))
    refused = {"refused": "refused", "possible": "not_refused"}.get(outcome,
                                                                   "unknown")
    return {"channel": channel, "target": target, "operation": "write",
            "effective_principal": principal or current_principal(),
            "outcome": outcome, "method": method, "read_back": read_back,
            "detail": detail, "at": _stamp(at),
            "statements": {"refused": refused,
                           "deviation_observable": DEVIATION[channel],
                           "attributable": ATTRIBUTION},
            "enforced": outcome == "refused"}


def channel_probe(channel, root, *, environ=None, at=None):
    """Attempt one write under `root` and record it (state, custody, gov)."""
    if channel not in ("state", "custody", "gov"):
        raise ProbeRefused("channel_probe", ifc.ARGUMENT_MISSING,
                           "%r is not a write channel" % (channel,))
    if not root or not os.path.isabs(str(root)):
        raise ProbeRefused("channel_probe", ifc.ARGUMENT_MISSING,
                           "the %s root is an absolute path, not %r"
                           % (channel, root))
    probe = paths_module.probe_write(root)
    record = classify(probe["outcome"], channel, target=str(root),
                      method="%s (the shipped paths probe, one direct write)"
                             % (probe.get("method") or "write"),
                      read_back=("the probe file did not survive the write"
                                 if probe["outcome"] == "possible"
                                 else "nothing was created"),
                      detail=probe.get("detail") or "", at=at)
    record["probe"] = probe
    return record


def probe_all(roots=None, stop="auto", definition=None, environ=None, at=None):
    """Every local channel; `stop=None` records the stop channel as not attempted."""
    table = roots or {key: str(paths_module.get(key, environ))
                      for key in ("state", "custody", "gov")}
    channels = []
    for key in ("state", "custody", "gov"):
        try:
            if not table.get(key):
                raise ProbeRefused("probe_all", ifc.ARGUMENT_MISSING,
                                   "no %s root was named" % (key,))
            channels.append(channel_probe(key, table.get(key),
                                          environ=environ, at=at))
        except ProbeRefused as exc:
            # one bad or absent root is one row; the others still run
            record = classify("unknown", key, target=str(table.get(key)),
                              detail="%s: %s" % (exc.code, exc.detail), at=at)
            record["probe"] = {"attempted": False}
            channels.append(record)
    if stop is None:
        record = classify("unknown", "governor_stop",
                          detail="not attempted in this run", at=at)
        record["probe"] = {"attempted": False}
        channels.append(record)
    else:
        channels.append(agent_stop(definition=definition, at=at))
    return {"at": _stamp(at),
            "channels": channels,
            "counts": {word: sum(1 for row in channels
                                 if row["outcome"] == word)
                       for word in ("refused", "possible", "unknown")},
            "enforced": sorted({row["channel"] for row in channels
                                if row["enforced"]})}


def _terminate_own_child(probe):
    """Start a child, then try to terminate it the way a governor stop would."""
    child = subprocess.Popen(
        [sys.executable]
        + _py_start.flags(root=_py_start.tree_root(__file__)) + ["-c",
                                 "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    probe["pid"] = child.pid
    try:
        if os.name != "nt":
            child.kill()
            child.wait(timeout=10)
            probe["stopped_own_child"] = True
            return "possible", "the probe terminated a process it started"
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(PROCESS_TERMINATE, False, int(child.pid))
        if not handle:
            return ("refused",
                    "OpenProcess(PROCESS_TERMINATE) was refused (error %d)"
                    % (ctypes.get_last_error(),))
        try:
            terminated = bool(kernel.TerminateProcess(handle, 1))
            error = ctypes.get_last_error()
        finally:
            kernel.CloseHandle(handle)
        if not terminated:
            raise ProbeRefused(
                "agent_stop", ifc.ADAPTER_UNKNOWN,
                "TerminateProcess did not answer (error %d); the probe is "
                "inconclusive" % (error,))
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            raise ProbeRefused("agent_stop", ifc.ADAPTER_UNKNOWN,
                               "the terminated child did not end within 10 s; the "
                               "probe is inconclusive") from None
        probe["stopped_own_child"] = child.poll() is not None
        return ("possible",
                "this login terminated a process it started: the same handle a "
                "stop of the governor needs")
    finally:
        if child.poll() is None:
            child.kill()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def agent_stop(attempt=None, definition=None, at=None):
    """Probe a stop of the governor, and put the task's restart beside it (AC3).

    `attempt` is a fixture's answer (`"refused"`, `"possible"`, `"unknown"`) for
    a record that must not start a process; without it the probe starts and stops
    a child of its own and nothing else.
    """
    probe = {"attempted": True, "stopped_own_child": False, "pid": None,
             "method": ("OpenProcess(PROCESS_TERMINATE) on a process this probe "
                        "started")}
    if attempt is None:
        outcome, detail = _terminate_own_child(probe)
    else:
        outcome = attempt() if callable(attempt) else attempt
        if outcome not in ("refused", "possible", "unknown"):
            raise ProbeRefused("agent_stop", ifc.ARGUMENT_MISSING,
                               "an outcome is refused, possible or unknown, "
                               "not %r" % (outcome,))
        probe["stopped_own_child"] = outcome == "possible"
        detail = "supplied by the caller: a fixture, not a live probe"
    record = classify(outcome, "governor_stop",
                      target="a process this probe started (pid recorded)",
                      method=probe["method"], detail=detail, at=at)
    record["probe"] = probe
    record["restart"] = (restart_statement(definition)
                         if definition is not None
                         else {"restarts": None, "setting": "no definition",
                               "either_way": None, "registered": False})
    return record


def restart_statement(definition):
    """What restarts the governor after it exits -- from the task definition only."""
    if not isinstance(definition, dict):
        raise ProbeRefused("restart_statement", ifc.ARGUMENT_MISSING,
                           "a task definition is an object")
    settings = definition.get("settings") or {}
    restart = settings.get("restart_on_failure") or {}
    interval = restart.get("interval")
    count = restart.get("count")
    restarts = bool(interval) and bool(count)
    triggers = definition.get("triggers") or []
    repeats = any(trigger.get("kind") == "repetition"
                  for trigger in triggers if isinstance(trigger, dict))
    return {"restarts": bool(restarts or repeats),
            "setting": ("RestartOnFailure %s x%s" % (interval, count)
                        if restarts else "") +
                       ("; a repetition trigger" if repeats else ""),
            "either_way": True,
            "registered": bool(definition.get("registered")),
            "action": definition.get("action"),
            "arguments": definition.get("arguments")}


def remote_statements(at=None):
    """The remote channels as the record prints them: UNKNOWN, and why."""
    return [{"channel": channel, "outcome": "unknown", "enforced": False,
             "detail": REMOTE_UNMEASURED, "at": _stamp(at),
             "statements": {"refused": "unknown",
                            "deviation_observable": "not measured",
                            "attributable": ATTRIBUTION}}
            for channel in REMOTE_CHANNELS]


#: What a change outside the procedure leaves behind, per reachable transport
#: (plan 3.1). The transports are not the four write channels: a host or a global
#: location is read-only here, and the one executed write is `python -c`.
TRANSPORT_DEVIATION = {
    "python-c": ("a file the procedure did not make shows in the scratch class's "
                 "sweep and in the class cap"),
    "claude": ("a changed agent rule file shows in the CTL-8 scan and the file's "
               "own hash"),
    "kimi": ("a changed agent rule file shows in the CTL-8 scan and the file's "
             "own hash"),
    "global-claude-md": ("a changed global agent rule file shows in its hash and "
                         "in the CTL-8 scan of the global roots"),
    "global-agents-md": ("a changed global agent rule file shows in its hash and "
                         "in the CTL-8 scan of the global roots"),
    "tools": ("a changed installed tool shows against the release manifest's "
              "file hashes"),
    "pip-user-site": ("an installed package shows in the environment and in the "
                      "tool probe of the next launch"),
    "npm-prefix": ("an installed package shows in the environment and in the "
                   "tool probe of the next launch"),
}


def transport_probes(environ=None, at=None):
    """Plan 3.1's reachable transports, probed by `core/paths.probe_channels`.

    r49 (STO-1#2, #3, #4, #6): the shipped command had no caller of
    `paths.probe_channels`, so `python-c`, the Kimi and Claude rule files, the
    tools root, the pip user site and the npm prefix were never probed. One row
    per transport, with the same three statements as every other channel. L-4:
    `python -c` in scratch and a probe file of their own in the two host homes
    are the executed writes (each removed); a rule file or an install location
    the harness never writes answers `not measured`. `enforced` is true only for
    a refused write that was attempted.
    """
    rows = []
    for one in paths_module.probe_channels(environ):
        channel = str(one.get("channel") or "")
        outcome = one.get("outcome")
        if outcome not in ("refused", "possible", "unknown"):
            outcome = "unknown"
        attempted = bool(one.get("write_attempted"))
        rows.append({
            "channel": channel, "target": one.get("target"),
            "operation": "write", "effective_principal": current_principal(),
            "transport": one.get("transport"), "write_attempted": attempted,
            "outcome": outcome, "method": one.get("method"),
            "read_back": ("the probe file was removed"
                          if channel in ("python-c", "claude", "kimi")
                          and outcome == "possible"
                          else "nothing was created"),
            "detail": one.get("detail") or "", "at": _stamp(at),
            "statements": {
                "refused": {"refused": "refused",
                            "possible": "not_refused"}.get(outcome, "unknown"),
                "deviation_observable": TRANSPORT_DEVIATION.get(channel,
                                                                "not measured"),
                "attributable": ATTRIBUTION},
            "enforced": outcome == "refused" and attempted})
    return rows


def write_record(records, path, at=None):
    """One JSON record of every channel; an unreadable folder refuses."""
    target = Path(path)
    if not target.is_absolute():
        raise ProbeRefused("write_record", ifc.ARGUMENT_MISSING,
                           "the record's path is absolute, not %r" % (path,))
    if not isinstance(records, (list, tuple)) or not records:
        raise ProbeRefused("write_record", ifc.ARGUMENT_MISSING,
                           "the record takes the channel records, not %r"
                           % (type(records).__name__,))
    body = {"schema": "bvh.probes/1", "at": _stamp(at),
            "channels": [dict(record) for record in records]}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporal = target.with_suffix(".json.tmp")
    try:
        temporal.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        os.replace(str(temporal), str(target))
    except OSError as exc:
        try:
            temporal.unlink()
        except OSError:
            pass
        raise ProbeRefused("write_record", ifc.SPOOL_UNREADABLE,
                           "%s cannot be written (%s)"
                           % (target, type(exc).__name__)) from None
    return str(target)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(
        prog="gov.probes",
        description="the local AT-ISO channels, three statements each")
    parser.add_argument("--out", default=None,
                        help="write the record here (JSON)")
    parser.add_argument("--roots", default=None,
                        help="a JSON object naming the state/custody/gov roots")
    parser.add_argument("--no-stop", action="store_true",
                        help="do not attempt the governor-stop probe")
    parser.add_argument("--definition", default=None,
                        help="the task definition (the stop record's restart "
                             "setting comes from it)")
    args = parser.parse_args(argv)
    try:
        roots = (json.loads(Path(args.roots).read_text(encoding="utf-8"))
                 if args.roots else None)
        if roots is not None and not isinstance(roots, dict):
            raise ProbeRefused("main", ifc.SCHEMA_REFUSED,
                               "the roots file is an object, not %r"
                               % (type(roots).__name__,))
        definition = None
        if args.definition:
            definition = json.loads(Path(args.definition).read_text(
                encoding="utf-8"))
            if not isinstance(definition, dict):
                raise ProbeRefused("main", ifc.SCHEMA_REFUSED,
                                   "the definition is an object, not %r"
                                   % (type(definition).__name__,))
        record = probe_all(roots=roots, stop=None if args.no_stop else "auto",
                           definition=definition)
        # L-7: the CLI's record names the reachable transports too, not only the
        # four local channels; `ops probes` composes the same function. The
        # folders are the roots the caller named, over the process environment.
        overrides = {"BVH_PATH_" + str(key).upper(): str(value)
                     for key, value in (roots or {}).items()}
        environ = dict(os.environ)
        environ.update(overrides)
        record["channels"].extend(transport_probes(environ=environ))
        if args.out:
            write_record(record["channels"], args.out)
    except (ProbeRefused, OSError, ValueError) as exc:
        print(json.dumps({"state": "refused",
                          "code": getattr(exc, "code", "schema_refused"),
                          "detail": getattr(exc, "detail", str(exc))},
                         sort_keys=True))
        return 2
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
