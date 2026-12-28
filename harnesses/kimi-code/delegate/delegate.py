#!/usr/bin/env python3
"""delegate — lean Windows subprocess wrapper for bounded external CLI workers.

Launches ONE configured CLI as a subprocess with a bounded task, captures output
safely, enforces a hard timeout with guaranteed process-tree kill via Windows Job
Objects, and emits exactly one JSON result envelope on stdout.

Transport only: no retries, no routing, no concurrency, no interpretation of
child output.

Exit codes: 0 (completed/failed), 64 (invalid), 70 (internal_error),
124 (timeout), 130 (interrupted).  Both ``completed`` and ``failed`` exit 0
by design — the JSON envelope is authoritative; ``child_exit_code`` carries
the child's result.  143 (POSIX SIGTERM) is intentionally omitted because
Windows has no POSIX SIGTERM.

Actual wall-clock ceiling ≈ timeout + default_kill_grace_seconds + overhead
(taskkill invocations, proc.wait, reader joins) ≈ timeout + grace + ~30 s.
The margin constants behind this estimate live in core/timeout_stack.py
(#108) — that module is the sizing authority; update it, not this prose.
With stall_guard enabled (TOOL-035) the deadline is a documented backstop
that triggers the evidence ladder instead of an immediate kill; add up to
stall_guard.MAX_ADDED_SECONDS (60 s) for the ladder, whose headroom lives
in the runner's post-breaker termination-request window (TOOL-036). Config
validation keeps the total inside the runner's derived wrapper deadline
(timeout_stack.runner_breaker_s).
"""

import argparse
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import stall_guard  # TOOL-035 (#106): condition-based kill predicate
import killauthority  # TOOL-036 (#107): single kill authority + KILL_SITES registry

# ---------------------------------------------------------------------------
# Platform guard
# ---------------------------------------------------------------------------

_IS_WINDOWS = sys.platform == "win32"

if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

# ---------------------------------------------------------------------------
# Exit codes
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_INVALID = 64
EXIT_INTERNAL = 70
EXIT_TIMEOUT = 124
# Budget expiry on a detached payload: reported, not killed (TOOL-033).
EXIT_DETACHED = 125
EXIT_INTERRUPTED = 130

# ---------------------------------------------------------------------------
# Windows base environment allowlist
# ---------------------------------------------------------------------------

_WINDOWS_BASE_ALLOWLIST = frozenset({
    "SystemRoot", "SystemDrive", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "TEMP", "TMP", "PATH", "PATHEXT", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    # Standard non-secret system vars several Windows CLIs require (grok's
    # launcher 401s without some of these; found by env bisection).
    "windir", "OS", "PUBLIC", "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH",
    "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
    "CommonProgramFiles", "CommonProgramFiles(x86)", "CommonProgramW6432",
})

# ---------------------------------------------------------------------------
# Resolved absolute paths for taskkill / icacls (avoid PATH/cwd hijack)
# ---------------------------------------------------------------------------

def _resolve_system_tool(name):
    """Resolve a System32 tool to an absolute path."""
    root = os.environ.get("SystemRoot", r"C:\Windows")
    return os.path.join(root, "System32", name)

_TASKKILL_EXE = _resolve_system_tool("taskkill.exe") if _IS_WINDOWS else "taskkill"
_ICACLS_EXE = _resolve_system_tool("icacls.exe") if _IS_WINDOWS else "icacls"
_POWERSHELL_EXE = (_resolve_system_tool(os.path.join("WindowsPowerShell", "v1.0", "powershell.exe"))
                   if _IS_WINDOWS else "powershell")

_MINIMAL_TOOL_ENV = None
if _IS_WINDOWS:
    _MINIMAL_TOOL_ENV = {}
    for _k in ("SystemRoot", "SystemDrive", "PATH", "PATHEXT", "TEMP", "TMP"):
        if _k in os.environ:
            _MINIMAL_TOOL_ENV[_k] = os.environ[_k]

# ---------------------------------------------------------------------------
# Job Object ctypes structures, constants, and typed kernel32 (Windows only)
# ---------------------------------------------------------------------------

if _IS_WINDOWS:
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    # Opt-in per agent (`allow_breakaway`): lets descendants escape the job via
    # CREATE_BREAKAWAY_FROM_JOB so deliberately-detached pipelines survive
    # worker exit.
    #
    # Timeout kills remain effective for descendants still reachable through
    # parent-PID links, because KillAuthority.terminate force-taskkills /T /F
    # them before closing the job. RESIDUAL: that reachability is exactly what
    # breakaway is bought to remove. A process that escaped the job AND whose
    # intermediate parent has already exited is in neither the job nor the /T
    # walk, so a timeout kill will not reach it — surviving the run is the
    # feature, and outliving a timeout is its cost. Enable per agent only
    # where an orphaned pipeline is preferable to a killed one.
    # TOOL-032 (#103): for allow_breakaway agents the delegate now launches
    # the worker via WMI (wmi_spawn_detached) entirely outside the job; this
    # flag remains only as the composition primitive tested by
    # test_breakaway.py.
    _JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x0400
    _JobObjectExtendedLimitInformation = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_QUERY_LIMIT_INFORMATION = 0x1000

    # Use WinDLL with use_last_error=True so ctypes.get_last_error() works.
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # Declare argtypes/restype for every Win32 call — default c_int truncates
    # 64-bit HANDLEs and makes get_last_error unreliable.
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE

    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    _k32.SetInformationJobObject.restype = wintypes.BOOL

    _k32.OpenProcess.argtypes = [
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    _k32.OpenProcess.restype = wintypes.HANDLE

    _k32.AssignProcessToJobObject.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE,
    ]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL

    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_void_p),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    # Breakaway is opt-in per agent config (`allow_breakaway`, default False):
    # with the flag unset, children calling CreateProcess(CREATE_BREAKAWAY_FROM_JOB)
    # fail, keeping all descendants inside the kill-on-close boundary (legacy
    # guarantee). With the flag set, detached grandchildren survive worker exit —
    # required for workers that launch supervised long-running pipelines.
    # Detached-payload agents (allow_breakaway) no longer pass through here —
    # see _run_detached_dispatch.
    def create_kill_on_close_job(allow_breakaway=False):
        """Create a Job Object that kills all assigned processes when the handle closes."""
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if allow_breakaway:
            info.BasicLimitInformation.LimitFlags |= _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        ok = _k32.SetInformationJobObject(
            job, _JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _k32.CloseHandle(job)
            raise ctypes.WinError(err)
        return job

    def assign_process_to_job(job, pid):
        """Open process by PID and assign to the Job Object. Returns the process handle."""
        handle = _k32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid,
        )
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if not _k32.AssignProcessToJobObject(job, handle):
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5): the process may have already exited, or
            # it is already in an incompatible job. Keep the handle — closing
            # it is still correct, and the job handle close will terminate
            # any descendants that did enter the job.
            if err != 5:
                _k32.CloseHandle(handle)
                raise ctypes.WinError(err)
        return handle

    def close_job(job):
        """Close the job handle. The kernel then terminates all processes in the job."""
        _k32.CloseHandle(job)

    def close_process_handle(handle):
        _k32.CloseHandle(handle)

    def is_pid_alive(pid):
        """Check if a process with the given PID is still running."""
        handle = _k32.OpenProcess(_PROCESS_QUERY_LIMIT_INFORMATION, False, pid)
        if not handle:
            return False
        _k32.CloseHandle(handle)
        return True

    _SYNCHRONIZE = 0x00100000

    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD

    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetExitCodeProcess.restype = wintypes.BOOL

    def open_waitable_process(pid):
        """Open a SYNCHRONIZE|query handle on pid. Raises CustodyError if it cannot.

        The CustodyError carries .winerror. ERROR_INVALID_PARAMETER (87) means
        the pid no longer exists — the spawned process died before custody was
        established, so nothing is running and a respawn abandons no payload.
        Any other error (e.g. ERROR_ACCESS_DENIED on a live process) must NOT
        be retried: a second spawn would strand the first payload outside
        every custody.
        """
        handle = _k32.OpenProcess(
            _SYNCHRONIZE | _PROCESS_QUERY_LIMIT_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            exc = CustodyError(
                f"OpenProcess({pid}) failed: {ctypes.WinError(err)}")
            exc.winerror = err
            raise exc
        return handle

    def reap_handle(handle, timeout_ms):
        """Wait up to timeout_ms for the process. Returns its exit code, or None if still running."""
        if _k32.WaitForSingleObject(handle, timeout_ms) != 0:  # WAIT_OBJECT_0
            return None
        code = wintypes.DWORD(0)
        if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise CustodyError(
                f"GetExitCodeProcess failed: {ctypes.WinError(ctypes.get_last_error())}")
        return code.value


# ---------------------------------------------------------------------------
# Configuration loading and validation
# ---------------------------------------------------------------------------

class ConfigError(Exception):
    """Raised when configuration is invalid."""


class CustodyError(Exception):
    """Raised when detached-payload custody cannot be established or verified.

    Distinct from ConfigError/InputError: custody failures are runtime launch
    failures and map to an internal_error envelope, never to a silent fallback
    into the kill-on-close job (TOOL-032, #103).
    """


class LaunchInterrupted(CustodyError):
    """Ctrl-C before the payload could start: nothing was launched.

    Kept apart from the other custody failures so the envelope says what
    happened — status "interrupted", exit 130 — instead of internal_error.
    """


# Placeholder substituted with the session id inside an agent's resume_args.
_RESUME_PLACEHOLDER = "{session_id}"


def _resolve_config_path():
    """Resolve the config path from DELEGATE_CONFIG env var or agents.json next to this file."""
    env_path = os.environ.get("DELEGATE_CONFIG")
    if env_path:
        if "\x00" in env_path:
            raise ConfigError("NUL byte in DELEGATE_CONFIG path")
        return Path(env_path)
    return Path(__file__).resolve().parent / "agents.json"


def _check_nul(value, name):
    """Reject NUL bytes in a string value."""
    if "\x00" in value:
        raise ConfigError(f"NUL byte present in {name}")


def _check_nul_list(values, name):
    for i, v in enumerate(values):
        if "\x00" in v:
            raise ConfigError(f"NUL byte present in {name}[{i}]")


def _validate_finite_number(val, name):
    """Require a finite, non-NaN, non-bool number."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"{name} must be a number")
    if not math.isfinite(val):
        raise ConfigError(f"{name} must be finite")


def _validate_env_name(name, agent_label):
    """Validate a single environment variable name."""
    if not name:
        raise ConfigError(f"Agent '{agent_label}': environment name must not be empty")
    if "=" in name:
        raise ConfigError(f"Agent '{agent_label}': environment name must not contain '='")
    _check_nul(name, f"agent '{agent_label}' env name")


# ---------------------------------------------------------------------------
# Model-mode dispatch (#96 / TOOL-031): "start subagent with model [x]"
# ---------------------------------------------------------------------------

# Twin of runner.PRODUCTION_RUNNER_PATTERNS — keep in sync. Model-mode has
# no task.json/scope/verifier surface, so the denylist runs over the task
# text only; production work belongs on the runner's gated path.
PRODUCTION_ENTRYPOINT_PATTERNS = (
    "run_week.ps1",
    "src.run_all",
    "src.run_weekly",
    "run_readiness_doctor",
    "morning_battery",
)

_CHILD_MARKER = "PROCTOR_CHILD"


def _harness_config_path():
    """kimi's own config.toml — the LIVE catalog, read at dispatch time.

    KIMI_CODE_HOME wins (the child home is injected separately, after this
    read), else ~/.kimi-code. A synced or pinned copy is exactly the surface
    that desynced on 2026-08-28 (#23), so nothing here is ever cached.
    """
    root = os.environ.get("KIMI_CODE_HOME") or os.path.join(
        os.path.expanduser("~"), ".kimi-code")
    return Path(root) / "config.toml"


def live_harness_models():
    """Model ids kimi currently resolves (the [models."id"] headers).

    Returns (ids, note). A note (missing/unreadable config) is reported, not
    swallowed: an unreadable catalog cannot validate anything, so callers
    refuse with the note. Regex-scan on purpose — stdlib has no TOML parser
    on 3.10 and only the header keys are needed; if kimi changes shape this
    returns nothing and dispatch fails loudly rather than guessing.
    """
    path = _harness_config_path()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return set(), f"harness config unreadable: {path} ({e})"
    ids = set()
    for m in re.finditer(r'^\[models\."([^"]+)"\]', text, re.M):
        ids.add(m.group(1))
    if not ids:
        return set(), f"no [models.*] entries found in {path}"
    return ids, None


def _model_family(model_id):
    """Same-family grouping for refusal alternatives: provider + base name
    before speed-tier suffixes (fireworks/glm-5p3-flash -> fireworks/glm-5p3)."""
    provider, _, name = model_id.partition("/")
    for suffix in ("-flash", "-fast", "-turbo", "-us", "-pro"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return f"{provider}/{name}"


def resolve_model_agent(cfg, model_id, write):
    """Synthesize the model-mode agent entry from the hardened template.

    The template lives in agents.json (ACL-hardened, worker-unwritable), so
    only the *validated* model id is ever interpolated into a command. The
    synthesized entry enforces the conversion's safety defaults regardless
    of the template: allow_breakaway is forced off and write_allowed is the
    caller's explicit --write (roster agents keep their own flag — one gate
    per surface).
    """
    template = cfg.get("model_dispatch_template")
    if not isinstance(template, dict):
        raise ConfigError(
            "model_dispatch_template missing from agents.json — model-mode "
            "dispatch requires the hardened template (see agents.example.json)")
    agent = json.loads(json.dumps(template))  # deep copy, no shared state
    agent["command"] = [tok.replace("{model}", model_id)
                        for tok in agent["command"]]
    if agent.get("resume_args"):
        agent["resume_args"] = [tok.replace("{model}", model_id)
                                for tok in agent["resume_args"]]
    agent["allow_breakaway"] = False
    agent["on_timeout"] = "kill_tree"
    agent["write_allowed"] = bool(write)
    return agent


def load_config():
    """Load and validate agents.json. Returns the parsed config dict. Raises ConfigError on any issue."""
    path = _resolve_config_path()
    try:
        if not path.exists():
            raise ConfigError(f"Configuration file not found: {path}")
    except (OSError, ValueError) as e:
        raise ConfigError(f"Cannot resolve configuration path: {e}")
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ConfigError(f"Cannot read configuration file: {e}")
    try:
        cfg = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"Configuration is not valid JSON: {e}")
    _validate_config(cfg, path)
    return cfg


def _print_timeout_knobs():
    """#108: emit this delegate's resolved timeout knobs as JSON on stdout.

    Discovery companion for `runner.py timeouts`: the runner owns the stack
    report, but the delegate owns its config, so it reports its own knobs.
    A config that fails validation is still reported (knobs_valid: false)
    so the caller can name the violation instead of crashing on it.
    """
    path = None
    try:
        path = _resolve_config_path()
        cfg = load_config()
        valid, error = True, None
    except ConfigError as e:
        valid, error = False, str(e)
        try:
            cfg = json.loads(path.read_text(encoding="utf-8")) if path else {}
        except Exception:
            cfg = {}
    out = {
        "knobs_valid": valid,
        "config_path": str(path) if path is not None else None,
        "max_timeout_seconds": cfg.get("max_timeout_seconds"),
        "default_kill_grace_seconds": cfg.get("default_kill_grace_seconds"),
        "agents": {name: {k: a.get(k) for k in
                          ("default_timeout", "minimum_timeout",
                           "maximum_timeout")}
                   for name, a in (cfg.get("agents") or {}).items()
                   if isinstance(a, dict)},
    }
    # TOOL-035/037: the stall_guard ladder adds up to worst_case_added_s past
    # the wall-clock deadline; the runner composes this into its timeouts
    # report, whose +120 breaker alone does not cover the +150 worst case.
    sg_block = cfg.get("stall_guard")
    sg_out = {"configured": sg_block is not None, "enabled": False,
              "worst_case_added_s": 0.0,
              "max_added_seconds_cap": stall_guard.MAX_ADDED_SECONDS}
    if isinstance(sg_block, dict):
        try:
            policy = stall_guard.StallPolicy.from_config(sg_block)
            sg_out["enabled"] = policy.enabled
            if policy.enabled:
                sg_out["worst_case_added_s"] = policy.worst_case_added_s()
        except stall_guard.PolicyError as e:
            sg_out["error"] = str(e)
    out["stall_guard"] = sg_out
    if error:
        out["error"] = error
    sys.stdout.write(json.dumps(out, indent=2, sort_keys=True) + "\n")
    return 0 if valid else EXIT_INVALID


def _validate_config(cfg, cfg_path):
    if not isinstance(cfg, dict):
        raise ConfigError("Configuration root must be an object")
    for field, typ in [
        ("allowed_workspace_roots", list),
        ("max_task_bytes", int),
        ("max_timeout_seconds", (int, float)),
        ("default_kill_grace_seconds", (int, float)),
        ("max_stdout_bytes", int),
        ("max_stderr_bytes", int),
        ("agents", dict),
    ]:
        if field not in cfg:
            raise ConfigError(f"Missing required field: {field}")
        if not isinstance(cfg[field], typ) or isinstance(cfg[field], bool):
            raise ConfigError(f"Field {field} must be of type {typ.__name__ if hasattr(typ, '__name__') else typ}")
    # Optional max_log_bytes
    if "max_log_bytes" in cfg:
        if not isinstance(cfg["max_log_bytes"], int) or isinstance(cfg["max_log_bytes"], bool):
            raise ConfigError("max_log_bytes must be an integer")
        if cfg["max_log_bytes"] <= 0:
            raise ConfigError("max_log_bytes must be positive")
    # TOOL-035 (#106): optional condition-based kill predicate block.
    if "stall_guard" in cfg:
        try:
            stall_guard.StallPolicy.from_config(cfg["stall_guard"])
        except stall_guard.PolicyError as e:
            raise ConfigError(str(e))
    if cfg["max_task_bytes"] <= 0:
        raise ConfigError("max_task_bytes must be positive")
    _validate_finite_number(cfg["max_timeout_seconds"], "max_timeout_seconds")
    if cfg["max_timeout_seconds"] <= 0:
        raise ConfigError("max_timeout_seconds must be positive")
    _validate_finite_number(cfg["default_kill_grace_seconds"], "default_kill_grace_seconds")
    if cfg["default_kill_grace_seconds"] < 0:
        raise ConfigError("default_kill_grace_seconds must be non-negative")
    if cfg["default_kill_grace_seconds"] > 60:
        raise ConfigError("default_kill_grace_seconds must not exceed 60")
    if cfg["max_stdout_bytes"] <= 0:
        raise ConfigError("max_stdout_bytes must be positive")
    if cfg["max_stderr_bytes"] <= 0:
        raise ConfigError("max_stderr_bytes must be positive")
    if not cfg["allowed_workspace_roots"]:
        raise ConfigError("allowed_workspace_roots must not be empty")
    for root in cfg["allowed_workspace_roots"]:
        if not isinstance(root, str):
            raise ConfigError("allowed_workspace_roots entries must be strings")
    if not cfg["agents"]:
        raise ConfigError("agents must not be empty")
    for name, agent in cfg["agents"].items():
        _validate_agent(name, agent, cfg["max_timeout_seconds"])
    # #96: optional hardened template for model-mode dispatch.
    if "model_dispatch_template" in cfg:
        tpl = cfg["model_dispatch_template"]
        _validate_agent("model_dispatch_template", tpl,
                        cfg["max_timeout_seconds"])
        if not any("{model}" in tok for tok in tpl["command"]):
            raise ConfigError(
                "model_dispatch_template.command must contain a {model} "
                "placeholder token")
        # TOOL-033: checked before the allow_breakaway guard so the error
        # names the knob that must not appear here, whichever is set.
        if tpl.get("on_timeout", "kill_tree") != "kill_tree":
            raise ConfigError(
                "model_dispatch_template.on_timeout must be 'kill_tree' "
                "(model-mode dispatch always owns its payload's lifetime)")
        if tpl.get("allow_breakaway"):
            raise ConfigError(
                "model_dispatch_template.allow_breakaway must be false "
                "(it is also forced off at resolve time)")


def _validate_agent(name, agent, global_max_timeout, check_executable=False):
    if not isinstance(agent, dict):
        raise ConfigError(f"Agent '{name}' must be an object")
    # command
    if "command" not in agent or not isinstance(agent["command"], list) or not agent["command"]:
        raise ConfigError(f"Agent '{name}': command must be a non-empty array")
    for arg in agent["command"]:
        if not isinstance(arg, str):
            raise ConfigError(f"Agent '{name}': command elements must be strings")
    _check_nul_list(agent["command"], f"agent '{name}' command")
    exe = agent["command"][0]
    if not os.path.isabs(exe):
        raise ConfigError(f"Agent '{name}': executable must be an absolute path")
    # Executable existence is checked lazily (check_executable=True) only for the
    # invoked agent: an unrelated agent whose CLI was uninstalled must not block runs.
    if check_executable:
        exe_path = Path(exe)
        if not exe_path.exists():
            raise ConfigError(f"Agent '{name}': executable does not exist: {exe}")
        if not exe_path.is_file():
            raise ConfigError(f"Agent '{name}': executable is not a regular file: {exe}")
    # prompt_delivery
    pd = agent.get("prompt_delivery")
    if pd not in ("stdin", "argument", "file"):
        raise ConfigError(f"Agent '{name}': prompt_delivery must be 'stdin', 'argument', or 'file'")
    # timeouts
    for field in ("default_timeout", "minimum_timeout", "maximum_timeout"):
        if field not in agent:
            raise ConfigError(f"Agent '{name}': missing {field}")
        _validate_finite_number(agent[field], f"Agent '{name}': {field}")
        if agent[field] <= 0:
            raise ConfigError(f"Agent '{name}': {field} must be positive")
    if agent["minimum_timeout"] > agent["maximum_timeout"]:
        raise ConfigError(f"Agent '{name}': minimum_timeout exceeds maximum_timeout")
    if not (agent["minimum_timeout"] <= agent["default_timeout"] <= agent["maximum_timeout"]):
        raise ConfigError(f"Agent '{name}': default_timeout must be within [minimum_timeout, maximum_timeout]")
    if agent["default_timeout"] > global_max_timeout:
        raise ConfigError(f"Agent '{name}': default_timeout exceeds global max_timeout_seconds")
    # environment_allowlist
    ea = agent.get("environment_allowlist", [])
    if not isinstance(ea, list):
        raise ConfigError(f"Agent '{name}': environment_allowlist must be an array")
    for v in ea:
        if not isinstance(v, str):
            raise ConfigError(f"Agent '{name}': environment_allowlist entries must be strings")
        _validate_env_name(v, name)
    # environment — fixed values
    env = agent.get("environment", {})
    if not isinstance(env, dict):
        raise ConfigError(f"Agent '{name}': environment must be an object")
    seen = set()
    for k, v in env.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ConfigError(f"Agent '{name}': environment keys and values must be strings")
        _validate_env_name(k, name)
        _check_nul(v, f"agent '{name}' environment value '{k}'")
        lc = k.lower()
        if lc in seen:
            raise ConfigError(f"Agent '{name}': case-fold collision in environment key '{k}'")
        seen.add(lc)
    # required_environment
    re_env = agent.get("required_environment", [])
    if not isinstance(re_env, list):
        raise ConfigError(f"Agent '{name}': required_environment must be an array")
    for v in re_env:
        if not isinstance(v, str):
            raise ConfigError(f"Agent '{name}': required_environment entries must be strings")
        _validate_env_name(v, name)
    # environment_passthrough
    ep = agent.get("environment_passthrough", False)
    if not isinstance(ep, bool):
        raise ConfigError(f"Agent '{name}': environment_passthrough must be a boolean")
    # write_allowed — metadata only, NOT an enforcement mechanism.  The child
    # runs with the caller's full token and filesystem permissions.  This field
    # is present for orchestration-layer policy decisions, not for confinement.
    wa = agent.get("write_allowed", False)
    if not isinstance(wa, bool):
        raise ConfigError(f"Agent '{name}': write_allowed must be a boolean")
    # allow_breakaway — opt-in JOB_OBJECT_LIMIT_BREAKAWAY_OK for workers that
    # must launch deliberately-detached long-running processes (e.g. weekly
    # pipeline orchestrators).
    # Default False preserves the legacy everything-dies-with-the-worker
    # guarantee. True = WMI-detached launch (TOOL-032): the payload is
    # parented to the WMI provider and survives launcher death.
    ab = agent.get("allow_breakaway", False)
    if not isinstance(ab, bool):
        raise ConfigError(f"Agent '{name}': allow_breakaway must be a boolean")
    if ab and pd == "stdin":
        raise ConfigError(
            f"Agent '{name}': allow_breakaway requires prompt_delivery "
            f"'argument' or 'file' — detached WMI launch (TOOL-032) cannot "
            f"pipe stdin to a process parented outside the job")
    # on_timeout (TOOL-033) — budget-phase semantics. "kill_tree" (default)
    # preserves the legacy everything-dies-with-the-dispatch guarantee.
    # "report_detached" turns budget expiry into a report instead of a kill;
    # it is only coherent for breakaway-capable agents — without
    # allow_breakaway nothing can outlive the job, so the report would lie.
    ot = agent.get("on_timeout", "kill_tree")
    if ot not in ("kill_tree", "report_detached"):
        raise ConfigError(
            f"Agent '{name}': on_timeout must be 'kill_tree' or "
            f"'report_detached', not {ot!r}")
    if ot == "report_detached" and not ab:
        raise ConfigError(
            f"Agent '{name}': on_timeout 'report_detached' requires "
            "allow_breakaway: true (without breakaway no payload can "
            "outlive the job, so the detached report would be a lie)")
    # resume_args — optional argv template for session resume (e.g. kimi's
    # ["-r", "{session_id}"]).  Exactly one element must contain the
    # placeholder.  Missing field = the agent does not support resume.
    ra = agent.get("resume_args")
    if ra is not None:
        if not isinstance(ra, list):
            raise ConfigError(f"Agent '{name}': resume_args must be an array")
        for v in ra:
            if not isinstance(v, str):
                raise ConfigError(f"Agent '{name}': resume_args entries must be strings")
        _check_nul_list(ra, f"agent '{name}' resume_args")
        placeholder_count = sum(v.count(_RESUME_PLACEHOLDER) for v in ra)
        if placeholder_count != 1:
            raise ConfigError(
                f"Agent '{name}': resume_args must contain exactly one "
                f"'{_RESUME_PLACEHOLDER}' placeholder")


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

class InputError(Exception):
    """Raised when invocation input is invalid."""


def _strip_extended_prefix(path_str):
    r"""Strip \\?\ extended-length prefix, converting \\?\UNC\ to \\."""
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[7:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _is_unc(path_str):
    """Check if a path is a UNC path (starts with \\\\)."""
    stripped = _strip_extended_prefix(path_str)
    return stripped.startswith("\\\\")


def _workspace_contained(ws_resolved, root_resolved):
    """Check if workspace is contained within an allowed root.

    Uses normcase on both sides and separator-aware prefix comparison.
    Rstrips trailing separators from the root so ``C:\\`` matches ``C:\\sub``.
    """
    ws_norm = os.path.normcase(ws_resolved)
    root_norm = os.path.normcase(root_resolved).rstrip(os.sep)
    if ws_norm == root_norm:
        return True
    return ws_norm.startswith(root_norm + os.sep)


def validate_workspace(workspace_arg, allowed_roots):
    """Resolve and validate the workspace path against allowed roots. Returns the resolved path string."""
    if "\x00" in workspace_arg:
        raise InputError("NUL byte in workspace path")
    try:
        ws = Path(workspace_arg).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as e:
        raise InputError(f"Workspace does not exist: {e}")
    if not ws.is_dir():
        raise InputError("Workspace is not a directory")
    ws_str = str(ws)
    ws_is_unc = _is_unc(ws_str)
    matched = False
    for root_arg in allowed_roots:
        try:
            root = Path(root_arg).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        root_str = str(root)
        root_is_unc = _is_unc(root_str)
        if ws_is_unc and not root_is_unc:
            continue
        if _workspace_contained(ws_str, root_str):
            matched = True
            break
    if not matched:
        raise InputError("Workspace is not within any allowed workspace root")
    return ws_str


def validate_task(task_text, max_task_bytes):
    """Validate task text: nonempty, no NUL, within byte limit. Returns the validated task string."""
    if "\x00" in task_text:
        raise InputError("NUL byte in task text")
    if not task_text:
        raise InputError("Task is empty")
    encoded = task_text.encode("utf-8")
    if len(encoded) > max_task_bytes:
        raise InputError("Task exceeds maximum allowed size")
    return task_text


# Session ids land on a command line, so the charset is deliberately tight:
# alphanumerics, underscore, hyphen only. Kimi session ids match this.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def validate_session_id(session_id):
    """Validate a --resume-from session id: nonempty, no NUL, safe charset."""
    if "\x00" in session_id:
        raise InputError("NUL byte in session id")
    if not session_id:
        raise InputError("Session id is empty")
    if not _SESSION_ID_RE.match(session_id):
        raise InputError("Session id contains invalid characters")
    return session_id


# Kimi headless runs print "To resume this session: kimi -r session_<id>".
_CHILD_SESSION_RE = re.compile(r"kimi -r (session_[A-Za-z0-9-]+)")


def extract_child_session_id(stdout_text, stderr_text):
    """Scan the bounded output tails for the child's resume hint.

    Returns the session id string, or None if no hint was found. Stderr is
    scanned first — kimi prints the resume footer there.
    """
    for text in (stderr_text, stdout_text):
        m = _CHILD_SESSION_RE.search(text)
        if m:
            return m.group(1)
    return None


def validate_timeout(timeout_arg, agent, max_timeout_seconds):
    """Validate and clamp the timeout value. Returns the resolved timeout in seconds."""
    if timeout_arg is None:
        val = float(agent["default_timeout"])
    else:
        try:
            val = float(timeout_arg)
        except (ValueError, TypeError):
            raise InputError("Timeout is not a valid number")
    if not math.isfinite(val) or val <= 0:
        raise InputError("Timeout must be a finite positive number")
    min_t = float(agent["minimum_timeout"])
    max_t = float(agent["maximum_timeout"])
    if val < min_t:
        raise InputError(f"Timeout below agent minimum ({min_t})")
    if val > max_t:
        raise InputError(f"Timeout above agent maximum ({max_t})")
    if val > float(max_timeout_seconds):
        raise InputError(f"Timeout above global maximum ({max_timeout_seconds})")
    return val


def check_required_environment(required_env):
    """Check that all required environment variables are present. Never prints values."""
    missing = []
    for var in required_env:
        if var not in os.environ:
            missing.append(var)
    if missing:
        raise InputError(f"Missing required environment variable(s): {', '.join(missing)}")


def build_child_environment(agent):
    """Construct the child process environment. Never logs values.

    Default: constructed from the Windows base allowlist + the agent's allowlist
    + fixed values. If the agent sets environment_passthrough: true (explicit
    opt-in for trusted CLIs whose launchers require the full user environment),
    the child inherits os.environ wholesale plus fixed values.
    """
    if agent.get("environment_passthrough", False):
        child_env = dict(os.environ)
        for k, v in agent.get("environment", {}).items():
            child_env[k] = v
        return child_env
    child_env = {}
    for var in _WINDOWS_BASE_ALLOWLIST:
        if var in os.environ:
            child_env[var] = os.environ[var]
    for var in agent.get("environment_allowlist", []):
        if var in os.environ:
            child_env[var] = os.environ[var]
    for k, v in agent.get("environment", {}).items():
        child_env[k] = v
    return child_env


# ---------------------------------------------------------------------------
# core/ modules (paths, scan_engine, skill_pins)
# ---------------------------------------------------------------------------

_CORE_DIR = os.path.dirname(os.path.abspath(__file__))


def _repo_root():
    """The checkout this file sits in, or None in the flat install."""
    here = _CORE_DIR
    for _ in range(4):
        here = os.path.dirname(here)
        if os.path.isdir(os.path.join(here, "core")):
            return here
    return None


def _core_module(name):
    """Load the harness's `core/<name>.py`: repo layout first, then flat install.

    The module is kept under one private key so a second call returns the same
    object — the exception classes must stay identical for callers.
    """
    key = "_delegate_core_" + name
    cached = sys.modules.get(key)
    if cached is not None:
        return cached
    import importlib.util
    candidates = [os.path.join(_CORE_DIR, name + ".py")]
    root = _repo_root()
    if root:
        candidates.insert(0, os.path.join(root, "core", name + ".py"))
    for candidate in candidates:
        if os.path.isfile(candidate):
            spec = importlib.util.spec_from_file_location(key, candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[key] = module
            return module
    raise RuntimeError(f"core/{name}.py not found beside the delegate or in a checkout")


def checked_scratch(path):
    """Every path this wrapper creates under the scratch class is resolved."""
    return _core_module("paths").resolve_scratch(path)


# ---------------------------------------------------------------------------
# Structured scratch root (#115)
# ---------------------------------------------------------------------------

# Everything this wrapper creates per dispatch (run directory, isolated home)
# lives under ONE structured root instead of the system %TEMP%: a temp path
# carries no dispatch identity, so nothing but pilot.py could ever sweep it and
# the operator's workstation had piled up 110 delegate-* run dirs and 114
# delegate-kimi-home-* homes (~450 MB). Under the root the layout is
# <root>/runs/<dispatch-id> and <root>/homes/<dispatch-id>, so a caller can
# find, reference, and remove one dispatch's state by id (runner.py owns that
# sweep; it resolves the same root). The default is workstation policy; the
# POSIX fallback only keeps the module usable off Windows.
SCRATCH_ROOT_ENV = "MODEL_PROCTOR_SCRATCH"
_DEFAULT_SCRATCH_ROOT = (r"C:\Dev\scratch\model-proctor" if _IS_WINDOWS
                         else os.path.join(tempfile.gettempdir(),
                                           "model-proctor-scratch"))
RUNS_DIRNAME = "runs"
HOMES_DIRNAME = "homes"

# A dispatch id becomes a path component under the root, so a caller-supplied
# value may not escape it.
_DISPATCH_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def scratch_root():
    """The structured scratch root for per-dispatch state (#115)."""
    return os.environ.get(SCRATCH_ROOT_ENV) or _DEFAULT_SCRATCH_ROOT


def _safe_dispatch_id(dispatch_id):
    """Return dispatch_id when it is usable as one path component, else None."""
    if (dispatch_id and dispatch_id not in (".", "..")
            and _DISPATCH_ID_RE.match(dispatch_id)):
        return dispatch_id
    return None


def scratch_dir(kind, prefix, dispatch_id=None):
    """Create and return a per-dispatch directory under the scratch root.

    With a dispatch id the path is deterministic — <root>/<kind>/<dispatch-id>
    — so a caller can reference and sweep exactly this dispatch's state. With
    no (or an unusable) id it is a fresh mkdtemp under <root>/<kind>; the
    historical prefixes are kept so pre-#115 leftovers stay recognizable.
    """
    base = checked_scratch(os.path.join(scratch_root(), kind))
    os.makedirs(str(base), exist_ok=True)
    safe_id = _safe_dispatch_id(dispatch_id)
    if safe_id:
        path = checked_scratch(os.path.join(str(base), safe_id))
        os.makedirs(str(path), exist_ok=True)
        return str(path)
    return tempfile.mkdtemp(prefix=prefix, dir=str(base))


# ---------------------------------------------------------------------------
# Run directory and ACL hardening
# ---------------------------------------------------------------------------

def create_run_dir(dispatch_id=None):
    """Create this dispatch's run directory under the scratch root and harden
    its ACLs. Returns (run_dir_path, acl_warning_bool)."""
    run_dir = scratch_dir(RUNS_DIRNAME, "delegate-", dispatch_id)
    acl_warning = False
    if _IS_WINDOWS:
        try:
            user = os.getlogin()
            domain = os.environ.get("USERDOMAIN", "")
            principal = f"{domain}\\{user}" if domain else user
            result = subprocess.run(
                [_ICACLS_EXE, run_dir, "/inheritance:r",
                 "/grant:r", f"{principal}:(OI)(CI)F"],
                capture_output=True, timeout=15, shell=False,
                env=_MINIMAL_TOOL_ENV,
            )
            if result.returncode != 0:
                acl_warning = True
        except Exception:
            acl_warning = True
    else:
        try:
            os.chmod(run_dir, 0o700)
        except OSError:
            acl_warning = True
    return run_dir, acl_warning


# ---------------------------------------------------------------------------
# Per-dispatch KIMI_CODE_HOME isolation (TOOL-013, issue #31)
# ---------------------------------------------------------------------------

_HOME_SEED_FILES = ("config.toml", "device_id", "region")
# STO-4: the operator's `credentials` directory is NOT seeded. It used to be,
# and every child home then held a copy of the operator's provider credentials
# — a secret in a directory nothing scanned and everything swept. A child takes
# its credential from its own profile (plan 3.1: the harness provisions none)
# or from the agent's `environment` / `api_key_env`, which is the delegate's
# existing seam. The home record below says so, per home.
HOME_SEED_RECORD = "home-seed.json"


def create_isolated_home(path=None, dispatch_id=None, pins=None,
                         pins_source=None, role="worker", pins_note=None):
    """Create an isolated KIMI_CODE_HOME. Returns the path, or None
    when isolation is disabled (DELEGATE_NO_HOME_ISOLATION=1).

    Kimi Code CLI auto-registers every CWD it runs in as a workspace and writes
    sessions under KIMI_CODE_HOME; without isolation, every dispatched task
    pollutes the user's real ~/.kimi-code (phantom workspaces, session bloat).
    The isolated home is seeded with the operator's *config* (config.toml,
    device_id, region) and never with the operator's credentials (STO-4): the
    `home-seed.json` record states what was copied and why credentials were
    not.

    With ``pins`` (RUN-4) the home also gets that role's pinned Superpowers
    skills, hashed against the lock before anything is placed; a drift raises
    PinRefused and the dispatch does not start.

    Lifecycle: the CALLER owns the home after the run. Wire logs for cost
    metering live under <home>/sessions/, so delegate never deletes it;
    callers remove it after metering (see runner/pilot.py), and a home this
    wrapper created sits at <scratch root>/homes/<dispatch-id> (#115) so the
    caller can match it to its dispatch and sweep it by age.

    Resume-handoff (owner directive 2026-09-30): when ``path`` is given, that
    existing home is REUSED as-is (no re-seed) so the child sessions persist
    across the task's dispatches and --resume-from can find them. The caller
    owns its lifecycle."""
    if os.environ.get("DELEGATE_NO_HOME_ISOLATION"):
        return None
    src = os.environ.get("KIMI_CODE_HOME") or os.path.join(
        os.environ.get("USERPROFILE", str(Path.home())), ".kimi-code")
    if path:
        # STO-1: a caller-supplied home is a write path like any other. It must
        # be inside the dispatch scratch class; an outside home is refused
        # rather than written to.
        home = str(checked_scratch(path))
        os.makedirs(home, exist_ok=True)
        if any(os.scandir(home)):
            return home  # existing home: reuse, keep its session store
    else:
        home = scratch_dir(HOMES_DIRNAME, "delegate-kimi-home-", dispatch_id)
    seeded = []
    for name in _HOME_SEED_FILES:
        s = os.path.join(src, name)
        if os.path.isfile(s):
            shutil.copy2(s, os.path.join(home, name))
            seeded.append(name)
    record = {
        "schema": "bvh.home-seed/v1",
        "seeded": seeded,
        "credentials_copied": False,
        "reason": "STO-4: the operator's credentials are never copied into a "
                  "child home; a child takes its own profile (plan 3.1)",
    }
    if pins is not None:
        pin_record = _core_module("skill_pins").seed(
            home, role, pins_source, pins)
        record["skills_pinned"] = pin_record["skills"]
    else:
        # Recorded, not silent: a reader of the home sees that no skill was
        # pinned and why. Whether that is allowed is the launch preflight's
        # decision (RUN-1), not this wrapper's.
        record["skills_pinned"] = None
        record["skills_pin_note"] = pins_note or "not_requested"
    with open(os.path.join(home, HOME_SEED_RECORD), "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2, sort_keys=True)
    return home


def skill_pins_source():
    """The installed Superpowers skills, derived from the configured skills root."""
    paths = _core_module("paths")
    return str(_core_module("skill_pins").default_source(paths.get("skills")))


def skill_pins_context():
    """(pins, source, note) from the shipped lock; pins is None when absent.

    None has two causes, both recorded in the home's `home-seed.json` by the
    absence of `skills_pinned`: no `versions.lock.json`, or no installed
    Superpowers skills tree beside the configured skills root. This wrapper is
    not the launch gate — RUN-1's preflight is, and it refuses launch when the
    Superpowers component or a pinned hash does not match. A source that
    *exists* but has drifted is not this case: `seed` refuses and the dispatch
    does not start.
    """
    pin_mod = _core_module("skill_pins")
    lock_path = pin_mod.shipped_lock_path()
    if lock_path is None:
        return None, None, "lock_missing"
    source = skill_pins_source()
    if not os.path.isdir(source):
        return None, None, "source_unavailable"
    return pin_mod.load_pins(pin_mod.load_lock(lock_path)), source, None


# ---------------------------------------------------------------------------
# Output capture (reader threads)
# ---------------------------------------------------------------------------

_DEFAULT_MAX_LOG_BYTES = 67108864  # 64 MiB


class OutputReader(threading.Thread):
    """Reads a pipe, writes raw bytes to a log file (bounded), and keeps a bounded in-memory tail.

    A threading.Lock guards _tail mutation in run() and the snapshot in
    get_result() to prevent BufferError when a caller decodes while the reader
    is still resizing the bytearray (e.g. after a join timeout caused by a
    grandchild holding the pipe write handle).
    """

    def __init__(self, pipe, log_path, max_tail_bytes, max_log_bytes=_DEFAULT_MAX_LOG_BYTES):
        super().__init__(daemon=True)
        self._pipe = pipe
        self._log_path = log_path
        self._max_tail_bytes = max_tail_bytes
        self._max_log_bytes = max_log_bytes
        self._tail = bytearray()
        self._truncated = False
        self._log_truncated = False
        self._error = None
        self._lock = threading.Lock()
        self._log_bytes_written = 0

    def run(self):
        try:
            with open(self._log_path, "wb") as f:
                while True:
                    chunk = self._pipe.read(8192)
                    if not chunk:
                        break
                    # Write to disk log only if under the disk bound.
                    if self._log_bytes_written < self._max_log_bytes:
                        remaining = self._max_log_bytes - self._log_bytes_written
                        if len(chunk) <= remaining:
                            f.write(chunk)
                            self._log_bytes_written += len(chunk)
                        else:
                            f.write(chunk[:remaining])
                            self._log_bytes_written += remaining
                            self._log_truncated = True
                        f.flush()
                    # Update in-memory tail under lock.
                    with self._lock:
                        self._tail.extend(chunk)
                        if len(self._tail) > self._max_tail_bytes:
                            excess = len(self._tail) - self._max_tail_bytes
                            del self._tail[:excess]
                            self._truncated = True
        except Exception as e:
            self._error = e
        finally:
            try:
                self._pipe.close()
            except Exception:
                pass

    def get_result(self):
        """Return (decoded_tail, tail_truncated, log_truncated, error)."""
        with self._lock:
            snapshot = bytes(self._tail)
        text = snapshot.decode("utf-8", errors="replace")
        return text, self._truncated, self._log_truncated, self._error


# ---------------------------------------------------------------------------
# Kill sequence
# ---------------------------------------------------------------------------
# TOOL-036 (#107): the kill sequence lives in killauthority.KillAuthority
# (same five steps, moved verbatim in behavior). Every exit path routes
# through one authority instance; the old inlined kill function is gone.


_WMI_CREATE_PS = (
    "$ErrorActionPreference = 'Stop'; "
    "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
    "-Arguments @{ CommandLine = $env:MP_DETACH_CL; CurrentDirectory = $env:MP_DETACH_CWD }; "
    "Write-Output (ConvertTo-Json -Compress -InputObject "
    "@{ ProcessId = $r.ProcessId; ReturnValue = $r.ReturnValue })"
)


# The first Win32_Process.Create on a freshly booted host races Winmgmt and
# PowerShell cold start (CI run 36264707350: the suite's first real WMI spawn
# failed on a cold runner while every later one passed; run 36266718079: each
# cold attempt errors in ~13 s and WMI stayed cold until ~75 s into the job).
# Five attempts with 5 s backoff cover that warm-up, and **one 100 s wall
# budget** bounds what they and their backoffs may spend together: 100 s keeps
# the budget's own message inside the runner wrapper's deadline
# (`timeout_s + timeout_stack.RUNNER_BREAKER_MARGIN_S`, 120 s), which a test
# compares. A nonzero ReturnValue is WMI's definitive answer and is never
# retried; an attempt with no clear answer is settled by its claim (below), so
# only an attempt whose claim the launcher itself won can ever be retried.
_WMI_SPAWN_ATTEMPTS = 5
_WMI_SPAWN_RETRY_BACKOFF_S = 5.0
_WMI_TOTAL_BUDGET_S = 100.0
_WMI_MIN_ATTEMPT_S = 5.0


def _budget_spent(attempts, budget_s, last_err):
    """The refusal a spent launch budget produces, naming both numbers."""
    detail = f": {last_err}" if last_err else ""
    return CustodyError(
        f"detached launch budget of {budget_s:.0f}s is spent after {attempts} "
        f"attempt(s){detail}")


def _attempts_spent(attempts, last_err):
    """The refusal when the attempts ran out while the budget still had room."""
    detail = f": {last_err}" if last_err else ""
    return CustodyError(
        f"the launch made all {attempts} attempt(s) and none answered{detail}")


def _claim_file(claim_prefix, attempt):
    """This attempt's claim: one file per attempt, in the run folder."""
    return "%s-%d-%d.json" % (claim_prefix, os.getpid(), attempt)


def _claim_pid(claim):
    """The pid a child's claim holds, or None if it holds no whole number.

    The claim is never empty: the bootstrap writes its pid to a temporary file
    and renames it onto the claim name, which is atomic on this platform, so a
    reader sees either no claim or the finished one.
    """
    try:
        with open(claim, "r", encoding="utf-8") as handle:
            text_hint = handle.read().strip()
    except OSError:
        return None
    return int(text_hint) if text_hint.isdigit() else None


def _settle_claim(claim):
    """Who owns the attempt: ("launcher", None) or ("child", pid-or-None).

    Called whenever an attempt has no clear answer (empty, junk, a timeout, an
    exception, an interrupt, or winerror 87 at OpenProcess). The launcher tries
    to create the claim exclusively:
      * it gets the file — the bootstrap's own rename can never land on an
        existing name, so the attempt can start nothing and a retry is safe;
      * it does not — the child created it, so the child runs or ran: its pid is
        the claim's, or None when the file holds no pid, which is "ran and
        ended before custody".
    """
    if not claim:
        return "launcher", None
    try:
        descriptor = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return "child", _claim_pid(claim)
    os.close(descriptor)
    return "launcher", None


def _ran_and_ended(detail, pid=None):
    who = f" (pid {pid})" if pid else ""
    return CustodyError(
        f"the detached payload{who} ran and ended before custody: its claim "
        f"exists, so it is not launched again{': ' + str(detail) if detail else ''}")


def _payload_rc_path(claim):
    """The payload's own exit code, named after the claim of ITS attempt.

    Named per claim so a run folder that is reused can never hand a stale code
    to a new dispatch.
    """
    return claim + ".rc"


def _read_payload_rc(path):
    """The exit code a payload that ended before custody reported, or None."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError:
        return None
    return int(text) if text.lstrip("-").isdigit() else None


def _settle_interrupt(claim):
    """Ctrl-C mid-call: settle the claim, then hand the child over, owned.

    The dispatch's wait loop sees `_interrupted` and terminates the tree
    through the kill authority, so a child that started is owned before it is
    killed — never left behind an abandoned second launch. When the launcher
    itself can take the claim, the attempt can start nothing and the interrupt
    is refused as an interrupt (status "interrupted", 130) without a launch.
    """
    global _interrupt_condition
    _interrupted.set()
    if not _interrupt_condition:
        _interrupt_condition = "received KeyboardInterrupt"
    owner, claim_pid = _settle_claim(claim)
    if owner == "launcher":
        raise LaunchInterrupted(
            "interrupted: no detached launch is started after Ctrl-C") from None
    if not claim_pid:
        raise LaunchInterrupted(
            "interrupted: the payload's claim holds no pid, so it is not "
            "launched again") from None
    try:
        return (claim_pid, open_waitable_process(claim_pid),
                _payload_rc_path(claim))
    except CustodyError as error:
        raise _ran_and_ended(error, claim_pid) from None


def wmi_spawn_detached(command_line, working_dir, claim_prefix, deadline=None):
    """Spawn a process via WMI Win32_Process.Create; returns a 3-tuple.

    The new process is parented to the WMI provider service, so it never
    enters this delegate's job object and survives the delegate's death —
    the actual escape that JOB_OBJECT_LIMIT_BREAKAWAY_OK only *permits*
    (and Python's subprocess never requests). The command line travels via
    the MP_DETACH_CL / MP_DETACH_CWD environment variables to avoid nested
    PowerShell quoting; the launcher runs under _MINIMAL_TOOL_ENV like
    taskkill/icacls. Raises CustodyError on any failure: there is no contained
    fallback for a caller that asked for detachment.

    **One wall budget** (`_WMI_TOTAL_BUDGET_S`, or the `deadline` the caller
    already began) covers every attempt and every backoff: each call gets what
    is left of it, no attempt starts with less than `_WMI_MIN_ATTEMPT_S` left,
    and no attempt starts after an interrupt. A call that comes back without an
    answer (empty, junk, a timeout, an exception, an interrupt) is settled by
    its **claim**: `claim_prefix` is required, and every attempt has its own
    `claim-<delegate pid>-<attempt>.json` in the run folder. The bootstrap
    writes its pid to a temporary file and renames it onto the claim name
    before it starts anything, so the claim is never empty and the rename can
    never land on a name the launcher has already taken. If the launcher can
    create that file instead, the attempt can never start and a retry is safe;
    if it cannot, the child is the owner — its pid is taken from the claim and
    it is taken into custody like a normal answer. So there are never two
    payloads and none without an owner.

    What this cannot cover: a pid reused between the claim and OpenProcess (the
    claim's pid is right, the process behind it is another one), and
    descendants a payload spawned before the delegate could take custody (they
    are outside the tree the kill authority walks — docs/kill-authority.md).

    Returns `(pid, handle, report)`: `report` is `<claim>.rc`, the file the
    bootstrap writes with the payload's own exit code before it exits. The
    dispatch reports a run as completed ONLY from that file; a payload that
    is already over when custody would be taken has `handle` None and the
    same report — an honest run reported from its own code, never a second
    launch. No report, no success.
    """
    if not _IS_WINDOWS:
        raise CustodyError("WMI detached launch is Windows-only")
    env = dict(_MINIMAL_TOOL_ENV)
    # A minimal environment has no LOCALAPPDATA, and PowerShell with none writes
    # its module cache to `Microsoft\Windows\PowerShell` beside its working
    # directory — which is the checkout. Give it a scratch one, removed after.
    appdata = tempfile.mkdtemp(prefix="mp-wmi-appdata-")
    env["LOCALAPPDATA"] = appdata
    env["APPDATA"] = appdata
    env["MP_DETACH_CL"] = command_line
    env["MP_DETACH_CWD"] = working_dir
    try:
        return _launch_through_wmi(env, deadline, command_line, claim_prefix)
    finally:
        # Every path out, a refusal or Ctrl-C included, drops the scratch folder.
        shutil.rmtree(appdata, ignore_errors=True)


def _launch_through_wmi(env, deadline, command_line, claim_prefix):
    """The attempt loop: one budget, one claim per attempt, always an owner."""
    if deadline is None:
        deadline = time.monotonic() + _WMI_TOTAL_BUDGET_S
    attempts = 0
    last_err = None
    while attempts < _WMI_SPAWN_ATTEMPTS:
        if _interrupted.is_set():
            raise LaunchInterrupted(
                "interrupted: no detached launch is started after Ctrl-C")
        remaining = deadline - time.monotonic()
        if remaining < _WMI_MIN_ATTEMPT_S:
            raise _budget_spent(attempts, _WMI_TOTAL_BUDGET_S, last_err)
        attempts += 1
        claim = _claim_file(claim_prefix, attempts)
        attempt_line = "%s %s" % (
            command_line, subprocess.list2cmdline([claim]))
        pid, detail = None, None
        try:
            pid, detail = _one_wmi_call(env, attempt_line, remaining)
        except KeyboardInterrupt:
            return _settle_interrupt(claim)
        if pid is None:
            owner, claim_pid = _settle_claim(claim)
            last_err = detail
            if owner == "launcher":
                _backoff(deadline, attempts)
                continue
            if claim_pid is None:
                raise _ran_and_ended(detail)
            pid = claim_pid
        try:
            return pid, open_waitable_process(pid), _payload_rc_path(claim)
        except CustodyError as error:
            if getattr(error, "winerror", None) != 87:
                raise
            owner, claim_pid = _settle_claim(claim)
            last_err = error
            if owner == "launcher":
                _backoff(deadline, attempts)
                continue
            # A short payload is done before custody can be taken; the bootstrap
            # writes its exit code before it exits, so an honest run is
            # reported rather than refused — and it is never launched twice.
            rc_file = _payload_rc_path(claim)
            if _read_payload_rc(rc_file) is not None:
                return claim_pid or pid, None, rc_file
            raise _ran_and_ended(error, pid or claim_pid) from None
    if deadline - time.monotonic() >= _WMI_MIN_ATTEMPT_S:
        raise _attempts_spent(attempts, last_err)
    raise _budget_spent(attempts, _WMI_TOTAL_BUDGET_S, last_err)


def _backoff(deadline, attempts):
    """The pause between attempts; there is none after the last one (N2)."""
    if attempts >= _WMI_SPAWN_ATTEMPTS:
        return
    pause = min(_WMI_SPAWN_RETRY_BACKOFF_S,
                max(0.0, deadline - time.monotonic()))
    if pause:
        time.sleep(pause)


def _one_wmi_call(env, command_line, remaining):
    """One PowerShell call: (pid, None) on a clear answer, else (None, error).

    Only a `ReturnValue` other than 0 is final (raised, never retried): WMI
    says no process was made — a missing exe gets
    `{"ReturnValue": 9, "ProcessId": null}`.

    `ReturnValue` 0 says a process WAS made. When its `ProcessId` is null,
    missing or not positive, the answer is unclear: the bootstrap may be
    running and may have started the payload, so this returns
    `(None, CustodyError(...))` and the attempt's **claim** decides — the
    launcher won it, so nothing started and a retry is safe; a child owns it,
    so that child's pid is adopted. Never final, never a second payload.
    """
    call_env = dict(env)
    call_env["MP_DETACH_CL"] = command_line
    try:
        out = subprocess.run(
            [_POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-Command",
             _WMI_CREATE_PS],
            capture_output=True, timeout=remaining, env=call_env, text=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, CustodyError(
            f"WMI launcher call failed without an answer: "
            f"{type(error).__name__}: {error}")
    lines = (out.stdout or "").strip().splitlines()
    try:
        payload = json.loads(lines[-1])
        rv = int(payload["ReturnValue"])
    except (ValueError, KeyError, TypeError, IndexError):
        return None, CustodyError(
            "WMI launcher returned no answer this process can read: "
            f"stdout={(out.stdout or '')[-200:]!r} "
            f"stderr={(out.stderr or '')[-200:]!r}")
    if rv != 0:
        raise CustodyError(f"Win32_Process.Create failed: ReturnValue={rv}")
    try:
        pid = int(payload["ProcessId"])
    except (KeyError, TypeError, ValueError):
        return None, CustodyError(
            "Win32_Process.Create answered 0 with no usable pid: "
            f"stdout={(out.stdout or '')[-200:]!r}")
    if pid <= 0:
        return None, CustodyError(
            f"Win32_Process.Create answered 0 with pid {pid}")
    return pid, None


def _spawn_detached_payload(spec_path, workspace, deadline):
    """Spawn the bootstrap and open its handle inside the launch's one budget.

    Returns `(pid, handle, report)`; `report` is the payload's own exit-code
    file, named after the claim of the attempt that produced this pid.
    """
    run_dir = os.path.dirname(spec_path)
    command_line = subprocess.list2cmdline(
        [sys.executable, "-c", _DETACH_BOOTSTRAP, spec_path])
    return wmi_spawn_detached(
        command_line, workspace, os.path.join(run_dir, "claim"),
        deadline=deadline)


_DETACH_BOOTSTRAP = (
    "import json, os, subprocess, sys, time\n"
    "claim = sys.argv[2] if len(sys.argv) > 2 else None\n"
    "\n"
    "def report(rc):\n"
    "    if claim:\n"
    "        with open(claim + '.rc', 'w') as done:\n"
    "            done.write(str(rc))\n"
    "\n"
    "if claim:\n"
    "    token = claim + '~'\n"
    "    with open(token, 'w') as mine:\n"
    "        mine.write(str(os.getpid()))\n"
    "    limit = time.monotonic() + 3.0\n"
    "    while True:\n"
    "        try:\n"
    "            os.rename(token, claim)\n"
    "            break\n"
    "        except FileExistsError:\n"
    "            try:\n"
    "                os.remove(token)\n"
    "            except OSError:\n"
    "                pass\n"
    "            sys.stderr.write('claim lost: %s already exists\\n' % claim)\n"
    "            sys.exit(125)\n"
    "        except OSError as error:\n"
    "            if time.monotonic() >= limit:\n"
    "                try:\n"
    "                    os.remove(token)\n"
    "                except OSError:\n"
    "                    pass\n"
    "                sys.stderr.write("
    "'claim could not be renamed into place: %s\\n' % error)\n"
    "                sys.exit(125)\n"
    "            time.sleep(0.05)\n"
    "\n"
    "try:\n"
    "    spec = json.load(open(sys.argv[1], 'r', encoding='utf-8'))\n"
    "    with open(spec['stdout_log'], 'wb') as out, "
    "open(spec['stderr_log'], 'wb') as err:\n"
    "        try:\n"
    "            rc = subprocess.call(spec['argv'], cwd=spec['cwd'], "
    "env=spec['env'], stdin=subprocess.DEVNULL, stdout=out, stderr=err)\n"
    "        except OSError as error:\n"
    "            err.write(('payload could not start: %s: %s (%s)\\n'"
    " % (type(error).__name__, error, spec['argv'][0])).encode('utf-8'))\n"
    "            err.flush()\n"
    "            rc = 127\n"
    "except BaseException as error:\n"
    "    sys.stderr.write('bootstrap failed: %s: %s\\n'"
    " % (type(error).__name__, error))\n"
    "    report(127)\n"
    "    sys.exit(127)\n"
    "\n"
    "report(rc)\n"
    "sys.exit(rc)\n"
)


def _read_log_capped(path, cap):
    """Read up to `cap` bytes of a run_dir log. Returns (text, truncated)."""
    try:
        with open(path, "rb") as f:
            data = f.read(cap + 1)
    except OSError:
        return "", False
    return data[:cap].decode("utf-8", errors="replace"), len(data) > cap


class SecretInChildEnv(InputError):
    """A value the detached dispatch must not write to disk: it refuses.

    The child env round-trips through detach_spec.json, so anything written
    there is a copy of a secret with no scanner over it — the same defect class
    as the credential home seeding (STO-4). Two refusals, names only, never a
    value:

      * a variable whose *name* is credential-shaped (KIMI_API_KEY,
        AWS_SECRET_ACCESS_KEY, anything with TOKEN/SECRET/KEY/PASSWORD/
        CREDENTIAL) is withheld from the spec;
      * a value that the scan engine recognises is withheld whatever its name.

    A detached child cannot read a secret the wrapper keeps in memory, so the
    ways forward are a contained dispatch (the value reaches the child through
    the process, not a file) or a child that reads its own credential profile.
    """

    def __init__(self, variables, rules):
        self.variables = list(variables)
        self.rules = list(rules)
        super().__init__(
            f"secret_in_child_env: {', '.join(self.variables)} "
            f"({', '.join(self.rules)}); a detached dispatch will not write "
            f"this environment to detach_spec.json (STO-4). Run the dispatch "
            f"contained, or give the child its own credential profile")


# Names whose value the detached spec may carry. Everything else is withheld:
# a whitelist, because a blacklist of names cannot see a secret under a
# harmless name (and the engine scan below is the second gate for that).
_WRITABLE_ENV_NAMES = frozenset(name.upper() for name in _WINDOWS_BASE_ALLOWLIST) | {
    "KIMI_CODE_HOME", "DELEGATE_HEARTBEAT_PATH", "DELEGATE_DISPATCH_ID",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONHASHSEED", _CHILD_MARKER.upper(),
}
_SECRET_NAME_HINTS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "PASSWD",
                      "CREDENTIAL")


def _env_name_writable(name):
    return not _credential_shaped(name) and str(name).upper() in _WRITABLE_ENV_NAMES


def _credential_shaped(name):
    """Does the name itself wear a credential's word? One rule (r41)."""
    upper = str(name).upper()
    return any(hint in upper for hint in _SECRET_NAME_HINTS)


def build_detach_spec(argv, workspace, child_env, run_dir):
    """The detached spec: only a non-secret, allowlisted subset of the env.

    No value of a withheld variable is written anywhere; the names are listed
    in `env_withheld` and the dispatch refuses (fail closed), so the child
    never starts with a secret silently missing either.
    """
    writable = {name: value for name, value in child_env.items()
                if _env_name_writable(name)}
    withheld = sorted(name for name in child_env if not _env_name_writable(name))
    # r41: a name that wears a credential's word is refused for the **name**, and
    # that refusal comes before the value scan -- `KIMI_API_KEY=<anything>` once
    # answered `secret_in_child_env` because its value also matched an engine
    # rule, which names the wrong reason. Both refusals stay: a value hit under a
    # harmless name is still `secret_in_child_env` (the scan below), and a name
    # the allowlist withholds is `env_not_persisted` last.
    shaped = sorted(name for name in withheld if _credential_shaped(name))
    if shaped:
        raise SecretInChildEnv(shaped, ["env_not_persisted"])
    engine = _core_module("scan_engine")
    # Every value is scanned, not only the writable ones: the engine rule is
    # what catches a secret under a harmless name, and the name rule is what
    # catches a credential-shaped name whose value looks like anything.
    hits = engine.scan_env(child_env)
    if hits:
        raise SecretInChildEnv([hit["name"] for hit in hits],
                               sorted({hit["rule"] for hit in hits}))
    if withheld:
        raise SecretInChildEnv(withheld, ["env_not_persisted"])
    return {
        "argv": argv,
        "cwd": workspace,
        "env": writable,
        "env_withheld": [],
        "stdout_log": os.path.join(run_dir, "stdout.log"),
        "stderr_log": os.path.join(run_dir, "stderr.log"),
    }


def write_detach_spec(path, spec):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(spec, f)


def _run_detached_dispatch(agent_name, agent, cfg, argv, workspace, child_env,
                           child_home, run_dir, acl_warning, timeout, start_time,
                           term_file=None):
    """Launch the worker OUTSIDE the delegate's job via WMI (TOOL-032, #103).

    Custody contract: the payload is parented to the WMI provider service, so
    an external actor killing this delegate cannot collapse it
    through the KILL_ON_JOB_CLOSE cascade — surviving the launcher is the
    feature; outliving the budget if the delegate dies first is the documented
    cost (see the design comment at the BREAKAWAY_OK constant).

    Fail-loud: any WMI failure returns internal_error and NOTHING is launched;
    there is no fallback to a job-contained Popen, because silently containing
    a payload the operator configured as detached inverts the guarantee.

    The full child_env (isolated KIMI_CODE_HOME, _CHILD_MARKER, allowlisted
    vars) round-trips through detach_spec.json inside the ACL-hardened
    run_dir; the bootstrap re-creates it verbatim, so TOOL-013 home isolation
    and the anti-nesting marker survive detachment.

    RESIDUAL: log caps are enforced at read-back, not live — a detached
    payload can grow stdout.log/stderr.log past max_log_bytes while it runs.
    """
    # TOOL-036: the terminate-request poll below assigns these module globals.
    global _interrupt_condition, _termination_requested
    spec_path = os.path.join(run_dir, "detach_spec.json")
    try:
        spec = build_detach_spec(argv, workspace, child_env, run_dir)
    except SecretInChildEnv as exc:
        # STO-4: the env never reaches the spec file. The variable name and
        # the rule are named; the value is not, here or in the envelope.
        return _make_result("invalid", agent=agent_name, run_dir=run_dir,
                            child_home=child_home, error=str(exc)), EXIT_INVALID
    write_detach_spec(spec_path, spec)
    pid = handle = report = None
    try:
        pid, handle, report = _spawn_detached_payload(
            spec_path, workspace, time.monotonic() + _WMI_TOTAL_BUDGET_S)
    except LaunchInterrupted as e:
        return _make_result("interrupted", agent=agent_name, run_dir=run_dir,
                            acl_warning=acl_warning, child_home=child_home,
                            error=str(e)), EXIT_INTERRUPTED
    except CustodyError as e:
        return _make_result("internal_error", agent=agent_name, run_dir=run_dir,
                            acl_warning=acl_warning, child_home=child_home,
                            error=f"detached custody unavailable: {e}"), EXIT_INTERNAL

    if handle is None:
        # The payload ended before custody could be taken; the bootstrap wrote
        # its own exit code before it exited, so this is an honest run reported
        # from that code — never a second launch and never a refusal.
        rc = _read_payload_rc(report) if report else None
        if rc is None:
            return _make_result(
                "internal_error", agent=agent_name, run_dir=run_dir,
                acl_warning=acl_warning, child_home=child_home,
                error="detached custody unavailable: the payload ended before "
                      "custody and left no exit code"), EXIT_INTERNAL
        stdout_text, stdout_trunc = _read_log_capped(
            spec["stdout_log"], cfg["max_stdout_bytes"])
        stderr_text, stderr_trunc = _read_log_capped(
            spec["stderr_log"], cfg["max_stderr_bytes"])
        return _make_result(
            "completed" if rc == 0 else "failed", agent=agent_name,
            child_exit_code=rc, duration=time.monotonic() - start_time,
            stdout_text=stdout_text, stderr_text=stderr_text,
            stdout_trunc=stdout_trunc, stderr_trunc=stderr_trunc,
            run_dir=run_dir, acl_warning=acl_warning,
            child_session_id=extract_child_session_id(stdout_text, stderr_text),
            child_home=child_home,
        ), EXIT_OK

    # TOOL-036: the delegate is the sole kill authority for the detached tree
    # too. The authority owns the bootstrap pid only — the waitable handle
    # stays with the finally below because the kill path reaps through it
    # AFTER terminate() runs (terminate would otherwise close it first).
    authority = killauthority.KillAuthority(
        pid, cfg["default_kill_grace_seconds"],
        tool_argv0=_TASKKILL_EXE, tool_env=_MINIMAL_TOOL_ENV,
    )

    deadline = time.monotonic() + timeout
    timed_out = False
    rc = None
    try:
        try:
            while True:
                if _interrupted.is_set():
                    break
                if term_file and os.path.exists(term_file):
                    # TOOL-036: same request channel as the contained path.
                    _termination_requested = True
                    _interrupted.set()
                    _interrupt_condition = (
                        "termination requested by external actor via "
                        "--terminate-request-file")
                    break
                rc = reap_handle(handle, 100)
                if rc is not None:
                    break
                if time.monotonic() >= deadline:
                    # Final reap: the payload may have exited at the deadline.
                    rc = reap_handle(handle, 0)
                    if rc is not None:
                        break
                    timed_out = True
                    break
        except KeyboardInterrupt:
            _interrupted.set()
            _interrupt_condition = "received KeyboardInterrupt"

        if _interrupted.is_set() or timed_out:
            # TOOL-033 (#104): budget expiry on a detached payload is a
            # REPORT, never a kill. The payload is WMI-parented outside every
            # job (TOOL-032), so it outlives this delegate by design; killing
            # at budget expiry is exactly the measured production harm this
            # ticket removes. Opt-in only: validation couples report_detached
            # to allow_breakaway (_validate_agent). Interruption is NOT a
            # budget event — the interrupted path below still terminates
            # (operator Ctrl+C / runner request is an explicit kill order).
            # release(), not terminate(): no kill ran, so the attribution
            # stays "none".
            if (timed_out and not _interrupted.is_set()
                    and agent.get("on_timeout", "kill_tree") == "report_detached"):
                authority.release()
                stdout_text, stdout_trunc = _read_log_capped(
                    spec["stdout_log"], cfg["max_stdout_bytes"])
                stderr_text, stderr_trunc = _read_log_capped(
                    spec["stderr_log"], cfg["max_stderr_bytes"])
                duration = time.monotonic() - start_time
                result = _make_result(
                    "payload_running_detached", agent=agent_name,
                    duration=duration,
                    stdout_text=stdout_text, stderr_text=stderr_text,
                    stdout_trunc=stdout_trunc, stderr_trunc=stderr_trunc,
                    run_dir=run_dir, acl_warning=acl_warning,
                    child_session_id=extract_child_session_id(
                        stdout_text, stderr_text),
                    child_home=child_home,
                    # Informational: the delegate-known bootstrap pid. Windows
                    # recycles pids; nothing may kill by this value later.
                    child_pid=pid,
                    error="dispatch budget expired; payload detached — "
                          "reported, not killed",
                )
                return result, EXIT_DETACHED
            # KillAuthority with job=None: taskkill /T /F from the
            # bootstrap pid still reaches the payload tree through
            # parent-PID links while the bootstrap is alive.
            if _interrupted.is_set():
                reason = ("runner_requested" if _termination_requested
                          else "interrupted")
            else:
                reason = "timeout"
            attribution = authority.terminate(reason)
            reap_handle(handle, 10000)
            stdout_text, stdout_trunc = _read_log_capped(
                spec["stdout_log"], cfg["max_stdout_bytes"])
            stderr_text, stderr_trunc = _read_log_capped(
                spec["stderr_log"], cfg["max_stderr_bytes"])
            duration = time.monotonic() - start_time
            status = "interrupted" if _interrupted.is_set() else "timeout"
            result = _make_result(
                status, agent=agent_name, duration=duration,
                stdout_text=stdout_text, stderr_text=stderr_text,
                stdout_trunc=stdout_trunc, stderr_trunc=stderr_trunc,
                run_dir=run_dir, acl_warning=acl_warning,
                child_session_id=extract_child_session_id(stdout_text, stderr_text),
                child_home=child_home,
                error=_interrupt_condition if _interrupted.is_set() else None,
                kill_authority=attribution,
            )
            return result, EXIT_INTERRUPTED if status == "interrupted" else EXIT_TIMEOUT

        duration = time.monotonic() - start_time
        stdout_text, stdout_trunc = _read_log_capped(
            spec["stdout_log"], cfg["max_stdout_bytes"])
        stderr_text, stderr_trunc = _read_log_capped(
            spec["stderr_log"], cfg["max_stderr_bytes"])
        # The rule: only the bootstrap's own report proves the payload ran.
        # A process that ended without one never gives a success, whatever its
        # exit code (a lost claim exits 125 and starts nothing); when the
        # report and the exit code differ, the report counts and the
        # difference is named.
        reported = _read_payload_rc(report) if report else None
        error = None
        if reported is None:
            status = "failed"
            child_code = rc if rc not in (0, None) else 125
            error = (f"the payload left no report ({report}): nothing proves "
                     f"it ran; the detached launcher exited {rc}")
        else:
            status = "completed" if reported == 0 else "failed"
            child_code = reported
            if rc is not None and rc != reported:
                error = (f"the payload's own report says {reported}; the "
                         f"detached launcher exited {rc}")
        result = _make_result(
            status, agent=agent_name, child_exit_code=child_code,
            duration=duration,
            stdout_text=stdout_text, stderr_text=stderr_text,
            stdout_trunc=stdout_trunc, stderr_trunc=stderr_trunc,
            run_dir=run_dir, acl_warning=acl_warning,
            child_session_id=extract_child_session_id(stdout_text, stderr_text),
            child_home=child_home, error=error,
        )
        authority.release()
        return result, EXIT_OK
    finally:
        close_process_handle(handle)


# ---------------------------------------------------------------------------
# Interruption handling
# ---------------------------------------------------------------------------

_interrupted = threading.Event()
_interrupt_condition = None
# TOOL-036: set when the interruption came from the runner's
# --terminate-request-file rather than a signal/KeyboardInterrupt; selects
# the delegate:runner_requested attribution.
_termination_requested = False


def _signal_handler(signum, frame):
    global _interrupt_condition
    _interrupted.set()
    _interrupt_condition = f"received signal {signum}"


def install_signal_handlers():
    """Install minimal signal handlers that only set a flag."""
    try:
        signal.signal(signal.SIGINT, _signal_handler)
    except (ValueError, OSError):
        pass
    try:
        signal.signal(signal.SIGTERM, _signal_handler)
    except (ValueError, OSError, AttributeError):
        pass


# ---------------------------------------------------------------------------
# Main run logic
# ---------------------------------------------------------------------------

def run_delegate(args):
    """Main entry point. Returns (result_dict, exit_code).

    Wrapped in a top-level exception guard so any escaping exception produces
    one sanitized internal_error JSON envelope (error = class name only).
    """
    start_time = time.monotonic()
    agent_name = args.agent or ("model:" + args.model if getattr(args, "model", None) else None)
    try:
        result, code = _run_delegate_inner(args, start_time, agent_name)
    except (ConfigError, InputError):
        raise  # already handled inside _run_delegate_inner
    except Exception as e:
        return _make_result("internal_error", agent=agent_name,
                            error=type(e).__name__), EXIT_INTERNAL
    except BaseException as e:
        if isinstance(e, KeyboardInterrupt):
            raise
        return _make_result("internal_error", agent=agent_name,
                            error=type(e).__name__), EXIT_INTERNAL
    # #96: the envelope states what was dispatched and with what write grant.
    if getattr(args, "model", None):
        result["model"] = args.model
        result["write_requested"] = bool(getattr(args, "write", False))
    return result, code


def _run_delegate_inner(args, start_time, agent_name):
    """Actual run logic. Raises ConfigError/InputError for validation, returns (dict, code) otherwise."""
    # TOOL-036: the wait loop / SIGINT path assign these module globals;
    # without this declaration the assignments made every later read
    # function-local (latent UnboundLocalError on the signal path).
    global _interrupt_condition, _termination_requested

    # #96 (QC E4): no unmanaged nesting. Every delegate child is marked with
    # the INJECTED PROCTOR_CHILD env var; a delegate that finds the marker in
    # its own environment is itself running inside a worker and may not open
    # new --model / --write dispatches (#86's unmanaged-nesting class).
    if os.environ.get(_CHILD_MARKER) and (getattr(args, "model", None)
                                          or getattr(args, "write", False)):
        return _make_result(
            "invalid", agent=agent_name,
            error="nested_dispatch_refused: this delegate is running inside "
                  "a worker; --model/--write spawns are not authorized from "
                  "child context"), EXIT_INVALID
    if getattr(args, "write", False) and not getattr(args, "model", None):
        return _make_result(
            "invalid", agent=agent_name,
            error="--write applies only to --model dispatch (#96): roster "
                  "agents carry their own write_allowed"), EXIT_INVALID

    # Load config
    try:
        cfg = load_config()
    except ConfigError as e:
        return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID

    # Find agent — by name, or synthesize from the hardened template for
    # model-mode dispatch (#96).
    if getattr(args, "model", None):
        # Live-catalog validation: a read of kimi's OWN config, never a
        # cached copy (#23). Config presence != serving — a listed id can
        # still 404 at the provider; that surfaces as a provider failure in
        # the envelope, which is the honest place for it.
        model_ids, note = live_harness_models()
        if note or args.model not in model_ids:
            alts = sorted(m for m in model_ids
                          if m != args.model
                          and _model_family(m) == _model_family(args.model))
            res = _make_result(
                "invalid", agent=agent_name,
                error="model_not_in_harness_catalog: "
                      + args.model + (f" ({note})" if note else ""),
            )
            res["catalog_size"] = len(model_ids)
            res["same_family_alternatives"] = alts
            res["hint"] = ("run catalog.py for the live list; kimi's config "
                           "is the catalog, and it rotates")
            return res, EXIT_INVALID
        try:
            agent = resolve_model_agent(cfg, args.model,
                                        getattr(args, "write", False))
        except ConfigError as e:
            return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID
        try:
            _validate_agent(agent_name, agent, cfg["max_timeout_seconds"],
                            check_executable=True)
        except ConfigError as e:
            return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID
    else:
        agents = cfg["agents"]
        if agent_name not in agents:
            return _make_result("invalid", error=f"Unknown agent: {agent_name}", agent=agent_name), EXIT_INVALID
        agent = agents[agent_name]

        # Lazily validate the invoked agent's executable (existence checks are deferred
        # from config load so an unrelated agent's missing CLI cannot block this run).
        try:
            _validate_agent(agent_name, agent, cfg["max_timeout_seconds"], check_executable=True)
        except ConfigError as e:
            return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID

    # Validate --resume-from and build the substituted resume argv. The invoked
    # agent must declare resume_args; substitution inserts the args immediately
    # after the executable: [command[0]] + resume_args + command[1:].
    resume_from = getattr(args, "resume_from", None)
    resume_argv = []
    if resume_from is not None:
        resume_args = agent.get("resume_args")
        if not resume_args:
            return _make_result(
                "invalid",
                error=f"Agent '{agent_name}' does not support resume (no resume_args configured)",
                agent=agent_name), EXIT_INVALID
        try:
            validate_session_id(resume_from)
        except InputError as e:
            return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID
        resume_argv = [a.replace(_RESUME_PLACEHOLDER, resume_from) for a in resume_args]

    # Validate task source
    if args.task is not None and args.task_file is not None:
        return _make_result("invalid", error="Cannot specify both --task and --task-file", agent=agent_name), EXIT_INVALID
    if args.task is None and args.task_file is None:
        return _make_result("invalid", error="Must specify either --task or --task-file", agent=agent_name), EXIT_INVALID

    # Read task
    try:
        if args.task_file is not None:
            if "\x00" in args.task_file:
                raise InputError("NUL byte in task-file path")
            task_path = Path(args.task_file)
            try:
                task_bytes = task_path.read_bytes()
            except OSError as e:
                raise InputError(f"Cannot read task file: {e}")
            try:
                task_text = task_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raise InputError("Task file is not valid UTF-8")
        else:
            task_text = args.task
    except InputError as e:
        return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID

    # #96 (QC C1): production-pattern work is not dispatchable ungated. The
    # denylist is the runner's, matched over the task text (model-mode has
    # no scope/verifier surface); production work belongs on the runner's
    # gated path, which owns the preflight-receipt and rollback doctrine.
    if getattr(args, "model", None):
        matched = [p for p in PRODUCTION_ENTRYPOINT_PATTERNS
                   if p in task_text.lower()]
        if matched:
            res = _make_result(
                "invalid", agent=agent_name,
                error="production_entrypoint_refused: model-mode dispatch is "
                      "ungated; tasks driving production entrypoints belong "
                      "on the runner path (init/verify/accept + preflight "
                      "receipts)")
            res["matched_patterns"] = matched
            return res, EXIT_INVALID

    # Validate task
    try:
        validate_task(task_text, cfg["max_task_bytes"])
    except InputError as e:
        return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID

    # Validate timeout
    try:
        timeout = validate_timeout(args.timeout, agent, cfg["max_timeout_seconds"])
    except InputError as e:
        return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID

    # TOOL-035: re-parse (cheap, pure) so the wait loop gets a typed policy;
    # from_config(None) yields the disabled legacy policy.
    stall_policy = stall_guard.StallPolicy.from_config(cfg.get("stall_guard"))

    # Validate workspace
    try:
        workspace = validate_workspace(args.workspace, cfg["allowed_workspace_roots"])
    except InputError as e:
        return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID

    # Check required environment
    try:
        check_required_environment(agent.get("required_environment", []))
    except InputError as e:
        return _make_result("invalid", error=str(e), agent=agent_name), EXIT_INVALID

    # Build child environment
    child_env = build_child_environment(agent)
    # Per-dispatch isolated KIMI_CODE_HOME (TOOL-013). Injected directly by the
    # parent — the agent allowlist governs inheritance, not wrapper invariants.
    pin_context = skill_pins_context()
    try:
        child_home = create_isolated_home(
            args.child_home, getattr(args, "dispatch_id", None),
            pins=pin_context[0], pins_source=pin_context[1],
            pins_note=pin_context[2])
    except _core_module("skill_pins").PinRefused as e:
        # RUN-4: no pinned skills, no dispatch. A pin drift is a config
        # refusal; any other failure stays an internal error (below).
        return _make_result("invalid", agent=agent_name,
                            error=f"skill pins: {e}"), EXIT_INVALID
    except PermissionError as e:
        # A --child-home outside the dispatch scratch class (STO-1 routing).
        return _make_result("invalid", agent=agent_name,
                            error=str(e)), EXIT_INVALID
    if child_home is not None:
        child_env["KIMI_CODE_HOME"] = child_home
    # #96 (QC E4): the nesting marker is INJECTED, never inherited — the
    # default allowlist builds the child env from scratch, so an inherited
    # marker would be stripped. Every delegate child carries it; a nested
    # delegate refuses --model/--write spawns (checked at entry above).
    child_env[_CHILD_MARKER] = "1"

    # #105 (TOOL-034): payload progress side channel. INJECTED like the
    # nesting marker and KIMI_CODE_HOME above — the agent allowlist governs
    # inheritance, not wrapper invariants. No flag -> no variable -> the
    # payload simply never emits, which readers report as "absent".
    if getattr(args, "heartbeat_file", None):
        child_env["DELEGATE_HEARTBEAT_PATH"] = args.heartbeat_file
    if getattr(args, "dispatch_id", None):
        child_env["DELEGATE_DISPATCH_ID"] = args.dispatch_id

    # Create run directory
    run_dir, acl_warning = create_run_dir(getattr(args, "dispatch_id", None))

    # TOOL-035 (#106): observation channel for the stall-guard ladder. The
    # heartbeat path is TOOL-034's DELEGATE_HEARTBEAT_PATH (injected above
    # when the runner forwards --heartbeat-file). For a standalone run with
    # the guard enabled and no --heartbeat-file, default the path into the
    # run_dir and inject it so the payload can emit. Stack-capture
    # request/response files live beside the heartbeat file; the payload
    # derives that directory from the path it already receives — no second
    # env var. Inert for legacy payloads that never look at it.
    heartbeat_path = getattr(args, "heartbeat_file", None)
    if stall_policy.enabled and not heartbeat_path:
        heartbeat_path = os.path.join(run_dir, stall_guard.HEARTBEAT_FILE)
        child_env["DELEGATE_HEARTBEAT_PATH"] = heartbeat_path

    # Build argv — resume args (if any) go immediately after the executable,
    # before the agent's fixed args.
    argv = [agent["command"][0]] + resume_argv + list(agent["command"][1:])
    task_file_in_run_dir = None
    stdin_mode = agent["prompt_delivery"] == "stdin"
    if agent["prompt_delivery"] == "argument":
        argv.append(task_text)
    elif agent["prompt_delivery"] == "file":
        task_file_in_run_dir = os.path.join(run_dir, "task.txt")
        with open(task_file_in_run_dir, "w", encoding="utf-8") as f:
            f.write(task_text)
        argv.append(task_file_in_run_dir)

    # TOOL-032 (#103): detached payloads launch via WMI outside the job.
    # The validator guarantees prompt_delivery is "argument" or "file" here,
    # so argv is complete and no stdin thread is needed.
    if agent.get("allow_breakaway", False):
        return _run_detached_dispatch(
            agent_name, agent, cfg, argv, workspace, child_env, child_home,
            run_dir, acl_warning, timeout, start_time,
            term_file=getattr(args, "terminate_request_file", None))

    # Launch — catch ValueError (NUL in env, etc.) alongside OSError
    try:
        proc = subprocess.Popen(
            argv,
            shell=False,
            cwd=workspace,
            env=child_env,
            stdin=subprocess.PIPE if stdin_mode else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (OSError, ValueError) as e:
        return _make_result("internal_error", error=f"Failed to launch child: {type(e).__name__}",
                            agent=agent_name, run_dir=run_dir, child_home=child_home), EXIT_INTERNAL

    # Anchor the deadline immediately after Popen so config/workspace/icacls
    # setup time does not eat the child's timeout budget.
    launch_time = time.monotonic()
    deadline = launch_time + timeout

    # Create Job Object and assign process.
    # Residual: there is a small window between Popen returning and
    # AssignProcessToJobObject completing where the child can spawn
    # descendants that never enter the job. stdlib subprocess has no
    # CREATE_SUSPENDED equivalent, so this window cannot be fully closed.
    # Mitigation: the kill sequence runs force taskkill /T /F BEFORE job
    # close, so out-of-job descendants are still reachable via parent-PID
    # links while the root is alive.
    job = None
    proc_handle = None
    job_warning = False
    if _IS_WINDOWS:
        try:
            job = create_kill_on_close_job(bool(agent.get("allow_breakaway", False)))
            proc_handle = assign_process_to_job(job, proc.pid)
        except Exception:
            job_warning = True
    # TOOL-036 (#107): one authority owns pid + job + process handle from
    # here on; every exit path below routes through it. On partial job-setup
    # failure it still closes whatever handles exist (release() is a pure
    # custody close).
    authority = killauthority.KillAuthority(
        proc.pid, cfg["default_kill_grace_seconds"],
        job=job, proc_handle=proc_handle,
        job_close=close_job if _IS_WINDOWS else None,
        proc_close=close_process_handle if _IS_WINDOWS else None,
        tool_argv0=_TASKKILL_EXE, tool_env=_MINIMAL_TOOL_ENV,
    )
    if job_warning:
        authority.release()

    # Start reader threads
    max_log = cfg.get("max_log_bytes", _DEFAULT_MAX_LOG_BYTES)
    stdout_log = os.path.join(run_dir, "stdout.log")
    stderr_log = os.path.join(run_dir, "stderr.log")
    stdout_reader = OutputReader(proc.stdout, stdout_log, cfg["max_stdout_bytes"], max_log)
    stderr_reader = OutputReader(proc.stderr, stderr_log, cfg["max_stderr_bytes"], max_log)
    stdout_reader.start()
    stderr_reader.start()

    # Deliver task via stdin in a daemon thread: a child that never reads stdin
    # would otherwise block proc.stdin.write() before the wait loop starts,
    # silently defeating the timeout. Delivery is best-effort.
    stdin_thread = None
    if stdin_mode:
        def _write_stdin(p=proc, t=task_text):
            try:
                p.stdin.write(t.encode("utf-8"))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    p.stdin.close()
                except (OSError, ValueError):
                    pass
        stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
        stdin_thread.start()

    # Wait with timeout — poll child BEFORE deadline check so a child that
    # exits at the deadline is reported as completed, not timeout.
    timed_out = False
    kill_reason = None      # TOOL-035: "condition_met_stall" | "wall_clock_backstop"
    kill_evidence = None    # TOOL-035: predicate evidence for the envelope
    # TOOL-036: external termination-request channel (the runner writes this
    # file at its wrapper deadline; the delegate stays the sole kill
    # authority and executes the kill itself).
    term_file = getattr(args, "terminate_request_file", None)
    try:
        while True:
            if _interrupted.is_set():
                break
            if term_file and os.path.exists(term_file):
                _termination_requested = True
                _interrupted.set()
                _interrupt_condition = ("termination requested by external "
                                        "actor via --terminate-request-file")
                break
            rc = proc.poll()
            if rc is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Final poll: the child may have exited during the last sleep.
                rc = proc.poll()
                if rc is not None:
                    break
                if stall_policy.enabled:
                    # TOOL-035 (#106): the deadline is a documented backstop,
                    # not a verdict. The ladder owns the clock from here
                    # (bounded by policy.worst_case_added_s(), which config
                    # validation keeps inside the runner's +120 wrapper).
                    verdict = stall_guard.run_escalation(
                        heartbeat_path, stall_policy,
                        proc_alive=lambda: proc.poll() is None,
                        interrupted=_interrupted.is_set)
                    if verdict.action == "kill":
                        timed_out = True
                        kill_reason = verdict.kill_reason
                        kill_evidence = verdict.evidence
                        break
                    if verdict.action == "interrupted":
                        break  # _interrupted is set; the interruption path runs
                    continue  # completed_race: re-poll; the child is exiting
                timed_out = True
                break
            time.sleep(min(0.1, remaining))
    except KeyboardInterrupt:
        _interrupted.set()
        _interrupt_condition = "received KeyboardInterrupt"

    # Handle interruption
    if _interrupted.is_set():
        # TOOL-036: the request-file path (Task 4) attributes differently
        # from a signal/KeyboardInterrupt; both are delegate-executed kills.
        reason = "runner_requested" if _termination_requested else "interrupted"
        attribution = authority.terminate(reason)
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        stdout_reader.join(timeout=10)
        stderr_reader.join(timeout=10)
        if stdin_thread:
            stdin_thread.join(timeout=5)
        duration = time.monotonic() - start_time
        stdout_text, stdout_trunc, stdout_log_trunc, _ = stdout_reader.get_result()
        stderr_text, stderr_trunc, stderr_log_trunc, _ = stderr_reader.get_result()
        result = _make_result(
            "interrupted",
            agent=agent_name,
            duration=duration,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            stdout_trunc=stdout_trunc,
            stderr_trunc=stderr_trunc,
            stdout_log_trunc=stdout_log_trunc,
            stderr_log_trunc=stderr_log_trunc,
            run_dir=run_dir,
            acl_warning=acl_warning,
            job_warning=job_warning,
            child_session_id=extract_child_session_id(stdout_text, stderr_text),
            child_home=child_home,
            error=_interrupt_condition,
            kill_authority=attribution,
        )
        return result, EXIT_INTERRUPTED

    # Handle timeout
    if timed_out:
        attribution = authority.terminate("timeout")
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        stdout_reader.join(timeout=10)
        stderr_reader.join(timeout=10)
        if stdin_thread:
            stdin_thread.join(timeout=5)
        duration = time.monotonic() - start_time
        stdout_text, stdout_trunc, stdout_log_trunc, _ = stdout_reader.get_result()
        stderr_text, stderr_trunc, stderr_log_trunc, _ = stderr_reader.get_result()
        result = _make_result(
            "timeout",
            agent=agent_name,
            duration=duration,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            stdout_trunc=stdout_trunc,
            stderr_trunc=stderr_trunc,
            stdout_log_trunc=stdout_log_trunc,
            stderr_log_trunc=stderr_log_trunc,
            run_dir=run_dir,
            acl_warning=acl_warning,
            job_warning=job_warning,
            child_session_id=extract_child_session_id(stdout_text, stderr_text),
            child_home=child_home,
            error=kill_reason,
            kill_evidence=kill_evidence,
            kill_authority=attribution,
        )
        return result, EXIT_TIMEOUT

    # Normal completion
    rc = proc.returncode
    stdout_reader.join(timeout=10)
    stderr_reader.join(timeout=10)
    if stdin_thread:
        stdin_thread.join(timeout=5)

    stdout_text, stdout_trunc, stdout_log_trunc, stdout_err = stdout_reader.get_result()
    stderr_text, stderr_trunc, stderr_log_trunc, stderr_err = stderr_reader.get_result()
    if stdout_err or stderr_err:
        duration = time.monotonic() - start_time
        result = _make_result(
            "internal_error",
            agent=agent_name,
            duration=duration,
            run_dir=run_dir,
            acl_warning=acl_warning,
            job_warning=job_warning,
            child_home=child_home,
            error=f"Reader thread error: {type(stdout_err or stderr_err).__name__}",
        )
        authority.release()
        return result, EXIT_INTERNAL

    duration = time.monotonic() - start_time
    status = "completed" if rc == 0 else "failed"
    result = _make_result(
        status,
        agent=agent_name,
        child_exit_code=rc,
        duration=duration,
        stdout_text=stdout_text,
        stderr_text=stderr_text,
        stdout_trunc=stdout_trunc,
        stderr_trunc=stderr_trunc,
        stdout_log_trunc=stdout_log_trunc,
        stderr_log_trunc=stderr_log_trunc,
        run_dir=run_dir,
        acl_warning=acl_warning,
        job_warning=job_warning,
        child_session_id=extract_child_session_id(stdout_text, stderr_text),
        child_home=child_home,
    )
    authority.release()
    return result, EXIT_OK


def _make_result(status, agent=None, child_exit_code=None, duration=None,
                 stdout_text="", stderr_text="", stdout_trunc=False, stderr_trunc=False,
                 stdout_log_trunc=False, stderr_log_trunc=False,
                 run_dir=None, acl_warning=False, job_warning=False,
                 child_session_id=None, child_home=None, error=None,
                 kill_evidence=None, kill_authority="none", child_pid=None):
    """Build the JSON result envelope."""
    return {
        "schema_version": 1,
        "status": status,
        "agent": agent,
        "child_exit_code": child_exit_code,
        "child_session_id": child_session_id,
        "child_home": child_home,
        "child_pid": child_pid,
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "stdout_truncated": stdout_trunc,
        "stderr_truncated": stderr_trunc,
        "stdout_log_truncated": stdout_log_trunc,
        "stderr_log_truncated": stderr_log_trunc,
        "run_dir": run_dir,
        "acl_warning": acl_warning,
        "job_warning": job_warning,
        "error": error,
        "kill_evidence": kill_evidence,
        "kill_authority": kill_authority,
    }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

class _NoJsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that does not print to stdout on --help.

    Standard argparse prints help to stdout and raises SystemExit(0).  We want
    --help to produce only help text (no JSON envelope) and exit 0.
    """

    def parse_args(self, args=None, namespace=None):
        try:
            return super().parse_args(args, namespace)
        except SystemExit as e:
            if e.code == 0:
                # --help: help was already printed, just exit 0
                raise
            # Argument error: argparse printed to stderr, emit invalid JSON
            result = _make_result("invalid", error="Invalid command-line arguments")
            sys.stdout.buffer.write(json.dumps(result).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()
            sys.exit(EXIT_INVALID)


def main():
    if "--print-timeout-knobs" in sys.argv[1:]:
        # #108 discovery report: no dispatch, so none of the dispatch
        # arguments apply; short-circuit before they are required.
        sys.exit(_print_timeout_knobs())
    install_signal_handlers()
    parser = _NoJsonArgumentParser(
        prog="delegate",
        description="Launch one configured external CLI worker with a bounded task.",
        add_help=True,
    )
    parser.add_argument("--workspace", required=True, help="Workspace directory path")
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--agent", help="Configured agent name (roster)")
    selector.add_argument("--model",
                          help="Dispatch by model id from the LIVE harness "
                               "catalog (#96): any [models.*] key in kimi's "
                               "config, validated at dispatch time")
    parser.add_argument("--write", action="store_true",
                        help="Model-mode only: mark the dispatch "
                             "write-capable (default read-only; "
                             "write_allowed is envelope metadata per the "
                             "delegate doctrine)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--task", help="Task text")
    group.add_argument("--task-file", help="Path to a UTF-8 task file")
    parser.add_argument("--timeout", type=float, default=None, help="Timeout in seconds")
    parser.add_argument("--resume-from", dest="resume_from", default=None,
                        help="Resume the child CLI session with this id "
                             "(requires resume_args in the agent config)")
    parser.add_argument("--child-home", dest="child_home", default=None,
                        help="Reuse an existing isolated home (the resume-handoff: sessions persist across dispatches)")
    parser.add_argument("--dispatch-id", dest="dispatch_id", default=None,
                        help="Runner-minted dispatch id (#105); injected into "
                             "the child environment for heartbeat correlation, "
                             "and used to name this dispatch's scratch dirs "
                             "(#115)")
    parser.add_argument("--heartbeat-file", dest="heartbeat_file", default=None,
                        help="Path the payload appends progress heartbeats to "
                             "(#105); injected as DELEGATE_HEARTBEAT_PATH")
    parser.add_argument("--terminate-request-file", dest="terminate_request_file",
                        default=None,
                        help="TOOL-036: path an external actor (the runner) "
                             "creates to request termination. The delegate "
                             "remains the sole kill authority and executes "
                             "the kill itself.")

    try:
        args = parser.parse_args()
    except SystemExit as e:
        if e.code == 0:
            sys.exit(0)
        sys.exit(e.code if e.code is not None else EXIT_INVALID)

    result, exit_code = run_delegate(args)
    try:
        sys.stdout.buffer.write(json.dumps(result).encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()
    except Exception:
        sys.exit(EXIT_INTERNAL)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
