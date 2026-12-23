#!/usr/bin/env python3
"""Test suite for delegate.py — unittest, temp dirs, Python fixture children.

Covers validation, execution, output, environment, lifecycle, unit, and
contract tests per the adjudicated review findings.
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import ast
from pathlib import Path

_DELEGATE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_DELEGATE_DIR))

import delegate  # noqa: E402

_IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# Fixture child script templates
# ---------------------------------------------------------------------------

_ECHO_STDIN = r'''
import sys
data = sys.stdin.buffer.read()
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
sys.exit(0)
'''

_ECHO_ARG = r'''
import sys
data = sys.argv[-1].encode("utf-8")
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
sys.exit(0)
'''

_ECHO_FILE = r'''
import sys
path = sys.argv[-1]
with open(path, "r", encoding="utf-8") as f:
    data = f.read()
sys.stdout.buffer.write(data.encode("utf-8"))
sys.stdout.buffer.flush()
sys.exit(0)
'''

_EXIT_CODE = r'''
import sys
code = int(sys.argv[1])
sys.exit(code)
'''

_DUAL_OUTPUT = r'''
import sys
sys.stdout.buffer.write(b"STDOUT_LINE\n")
sys.stderr.buffer.write(b"STDERR_LINE\n")
sys.stdout.buffer.flush()
sys.stderr.buffer.flush()
sys.exit(0)
'''

_LARGE_OUTPUT = r'''
import sys
for i in range(700000):
    sys.stdout.buffer.write(b"x")
sys.stdout.buffer.flush()
sys.exit(0)
'''

_LARGE_STDERR = r'''
import sys
for i in range(700000):
    sys.stderr.buffer.write(b"y")
sys.stderr.buffer.flush()
sys.exit(0)
'''

_INVALID_UTF8 = r'''
import sys
sys.stdout.buffer.write(b"\xff\xfe\xfd invalid utf8")
sys.stdout.buffer.flush()
sys.exit(0)
'''

_GRANDCHILD_SPAWNER = r'''
import os
import sys
import subprocess
import time

grandchild_script = r"""
import os
import sys
import time

pid_file = sys.argv[1]
with open(pid_file, "w") as f:
    f.write(str(os.getpid()))
f.close()

time.sleep(300)
"""

pid_file = sys.argv[-1]
script_path = pid_file + ".gc.py"
with open(script_path, "w") as f:
    f.write(grandchild_script)

p = subprocess.Popen(
    [sys.executable, script_path, pid_file],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    stdin=subprocess.DEVNULL,
)

time.sleep(2)
time.sleep(300)
'''

_GRANDCHILD_PIPE_INHERIT = r'''
import os
import sys
import subprocess
import time

# Grandchild inherits the child's stdout pipe — the reader thread will never
# see EOF until the grandchild is killed.
grandchild_script = r"""
import os
import sys
import time

pid_file = sys.argv[1]
with open(pid_file, "w") as f:
    f.write(str(os.getpid()))
f.close()

# Keep stdout (inherited) open so the reader thread stays blocked.
time.sleep(300)
"""

pid_file = sys.argv[-1]
script_path = pid_file + ".gc.py"
with open(script_path, "w") as f:
    f.write(grandchild_script)

# Do NOT redirect stdout — the grandchild inherits it.
p = subprocess.Popen(
    [sys.executable, script_path, pid_file],
    stderr=subprocess.DEVNULL,
    stdin=subprocess.DEVNULL,
)

time.sleep(2)
time.sleep(300)
'''

_PRINT_ENV = r'''
import os
import sys
for k, v in sorted(os.environ.items()):
    sys.stdout.buffer.write(f"{k}={v}\n".encode("utf-8"))
sys.stdout.buffer.flush()
sys.exit(0)
'''

_PRINT_CWD = r'''
import os
import sys
sys.stdout.buffer.write(os.getcwd().encode("utf-8") + b"\n")
sys.stdout.buffer.flush()
sys.exit(0)
'''

_PRINT_ARGV = r'''
import sys
for i, a in enumerate(sys.argv):
    sys.stdout.buffer.write(f"[{i}]={a}\n".encode("utf-8"))
sys.stdout.buffer.flush()
sys.exit(0)
'''

_PID_SLEEPER = r'''
import os
import sys
import time
pid_file = sys.argv[1]
with open(pid_file, "w") as f:
    f.write(str(os.getpid()))
time.sleep(300)
'''

# TOOL-035: wedged worker — heartbeats flow briefly then stop (stale),
# progress frozen, but a capture handler keeps answering with the identical
# frozen frame list. The conjunctive predicate must convict this child.
# The heartbeat path arrives via DELEGATE_HEARTBEAT_PATH (TOOL-034); the
# observation directory (stack request/capture files) is its dirname.
_STALL_GUARD_WEDGED = r'''
import json
import os
import time

hb = os.environ["DELEGATE_HEARTBEAT_PATH"]
hb_dir = os.path.dirname(hb)
for beat in range(3):
    with open(hb, "a", encoding="utf-8") as f:
        f.write(json.dumps({"beat": beat, "epoch": time.time(),
                            "counters": {"phase": "compile",
                                         "items_done": 0}}) + "\n")
    time.sleep(0.2)
req_path = os.path.join(hb_dir, "stack_request.json")
while True:
    if os.path.exists(req_path):
        try:
            with open(req_path, encoding="utf-8") as f:
                seq = json.load(f)["seq"]
            with open(os.path.join(hb_dir, "stack_capture_%d.json" % seq),
                      "w", encoding="utf-8") as f:
                json.dump({"seq": seq, "captured_at": time.time(),
                           "frames": ["compile.py:10:run",
                                      "cli.py:3:<module>"]}, f)
        except Exception:
            pass
    time.sleep(0.2)
'''

# TOOL-035: healthy worker — heartbeats keep flowing with advancing
# progress and changing frames. The predicate must never convict it; only
# the documented capacity backstop may fire, with live conjuncts on record.
_STALL_GUARD_PROGRESSING = r'''
import json
import os
import time

hb = os.environ["DELEGATE_HEARTBEAT_PATH"]
hb_dir = os.path.dirname(hb)
req_path = os.path.join(hb_dir, "stack_request.json")
beat = 0
while True:
    beat += 1
    with open(hb, "a", encoding="utf-8") as f:
        f.write(json.dumps({"beat": beat, "epoch": time.time(),
                            "counters": {"phase": "compile",
                                         "items_done": beat}}) + "\n")
    if os.path.exists(req_path):
        try:
            with open(req_path, encoding="utf-8") as f:
                seq = json.load(f)["seq"]
            with open(os.path.join(hb_dir, "stack_capture_%d.json" % seq),
                      "w", encoding="utf-8") as f:
                json.dump({"seq": seq, "captured_at": time.time(),
                           "frames": ["worker.py:%d:loop" % beat]}, f)
        except Exception:
            pass
    time.sleep(0.2)
'''

_NO_READ_STDIN_SLEEP = r'''
import sys
import time
# Never read stdin; just sleep. This is the scenario the stdin daemon
# thread exists to handle — a large task would block write() otherwise.
time.sleep(300)
'''

# Prints sys.argv and sys._xoptions so resume_args placement can be observed:
# resume_args using ["-X", "sessionid={session_id}"] are consumed by the
# interpreter only if they land before the script name (immediately after the
# executable); misordered args would instead show up in sys.argv.
_RESUME_ECHO = r'''
import sys
sys.stdout.buffer.write((repr(sys.argv) + "\n").encode("utf-8"))
sys.stdout.buffer.write((repr(getattr(sys, "_xoptions", {})) + "\n").encode("utf-8"))
sys.stdout.buffer.flush()
sys.exit(0)
'''

# Mimics kimi's headless resume footer on stderr.
_SESSION_FOOTER = r'''
import sys
sys.stdout.buffer.write(b"answer text\n")
sys.stderr.buffer.write(b"progress...\nTo resume this session: kimi -r session_abc123\n")
sys.stdout.buffer.flush()
sys.stderr.buffer.flush()
sys.exit(0)
'''

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def make_fixture_script(tmpdir, name, content):
    path = os.path.join(tmpdir, name + ".py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def make_agents_json(tmpdir, agents, roots=None, extra=None):
    cfg = {
        "allowed_workspace_roots": roots or [tmpdir],
        "max_task_bytes": 262144,
        "max_timeout_seconds": 7200,
        "default_kill_grace_seconds": 1,
        "max_stdout_bytes": 65536,
        "max_stderr_bytes": 65536,
        "agents": agents,
    }
    if extra:
        cfg.update(extra)
    path = os.path.join(tmpdir, "agents.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    return path


def make_agent(script_path, prompt_delivery="stdin", **kw):
    command = [sys.executable, script_path]
    if kw.get("extra_args"):
        command.extend(kw["extra_args"])
    return {
        "command": command,
        "prompt_delivery": prompt_delivery,
        "default_timeout": kw.get("default_timeout", 30),
        "minimum_timeout": kw.get("minimum_timeout", 5),
        "maximum_timeout": kw.get("maximum_timeout", 300),
        "environment_allowlist": kw.get("environment_allowlist", []),
        "environment": kw.get("environment", {}),
        "required_environment": kw.get("required_environment", []),
        "write_allowed": kw.get("write_allowed", False),
    }


def run_delegate(agent, workspace, task=None, task_file=None, timeout=None,
                 config_path=None, timeout_wrap=120, resume_from=None,
                 extra_argv=(), terminate_request_file=None):
    argv = [sys.executable, str(_DELEGATE_DIR / "delegate.py"),
            "--agent", agent, "--workspace", workspace]
    if task is not None:
        argv += ["--task", task]
    if task_file is not None:
        argv += ["--task-file", task_file]
    if timeout is not None:
        argv += ["--timeout", str(timeout)]
    if resume_from is not None:
        argv += ["--resume-from", resume_from]
    if terminate_request_file is not None:
        argv += ["--terminate-request-file", terminate_request_file]
    argv += list(extra_argv)
    env = dict(os.environ)
    if config_path:
        env["DELEGATE_CONFIG"] = config_path
    proc = subprocess.run(argv, capture_output=True, env=env, timeout=timeout_wrap)
    return (proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
            proc.returncode)


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------

def assert_one_json_line(testcase, stdout_text):
    """Assert stdout is exactly one nonempty line that is valid JSON."""
    stripped = stdout_text.strip()
    testcase.assertTrue(stripped, "stdout is empty")
    lines = stripped.split("\n")
    testcase.assertEqual(len(lines), 1,
                         f"Expected exactly 1 line on stdout, got {len(lines)}: {lines!r}")
    return json.loads(lines[0])


# Envelope schema: keys and their expected types (None means any type)
_ENVELOPE_KEYS = {
    "schema_version": int,
    "status": str,
    "agent": (str, type(None)),
    "child_exit_code": (int, type(None)),
    "child_session_id": (str, type(None)),
    "duration_seconds": (int, float, type(None)),
    "stdout": str,
    "stderr": str,
    "stdout_truncated": bool,
    "stderr_truncated": bool,
    "stdout_log_truncated": bool,
    "stderr_log_truncated": bool,
    "run_dir": (str, type(None)),
    "acl_warning": bool,
    "job_warning": bool,
    "child_home": (str, type(None)),
    "child_pid": (int, type(None)),
    "error": (str, type(None)),
    "kill_evidence": (dict, type(None)),
    "kill_authority": str,
}


def assert_envelope_schema(testcase, result):
    """Assert the result dict has the full envelope schema."""
    for key, typ in _ENVELOPE_KEYS.items():
        testcase.assertIn(key, result, f"Missing key: {key}")
        if result[key] is not None:
            testcase.assertIsInstance(result[key], typ,
                                      f"Key {key} has wrong type: {type(result[key])}")


def try_read_pid(path):
    """The pid the file holds, or None while it is absent or still empty.

    `os.path.exists` sees the file the instant it is created, before the
    writer has put a number in it; reading then raises or yields garbage.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def wait_for_pid(path, ceiling=90.0, interval=0.05):
    """The pid, waited for until the file holds a whole number."""
    end = time.monotonic() + ceiling
    while time.monotonic() < end:
        pid = try_read_pid(path)
        if pid is not None:
            return pid
        time.sleep(interval)
    raise AssertionError(f"{path} never held a whole pid")


def wait_until_dead(pid, ceiling=10.0, interval=0.05):
    """True as soon as `pid` is gone; the ceiling is a load guard only.

    A killed child is dead in milliseconds; the old fixed sleeps waited
    seconds for it. The 10 s ceiling is the deadline this test must meet.
    """
    end = time.monotonic() + ceiling
    while time.monotonic() < end:
        if not delegate.is_pid_alive(pid):
            return True
        time.sleep(interval)
    return not delegate.is_pid_alive(pid)


# ---------------------------------------------------------------------------
# Test base class
# ---------------------------------------------------------------------------

class DelegateTestBase(unittest.TestCase):
    """Base class with temp dirs, a hermetic scratch root, and cleanup."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="delegate-test-")
        self.workspace = tempfile.mkdtemp(prefix="delegate-ws-", dir=self.tmpdir)
        self.fixture_dir = tempfile.mkdtemp(prefix="delegate-fix-")
        # #115: run dirs and isolated homes live under the structured scratch
        # root, so the suite pins it to its own tree — a test must never write
        # into (or sweep) the operator's real C:\Dev\scratch\model-proctor.
        self.scratch = os.path.join(self.tmpdir, "scratch")
        self._old_scratch = os.environ.get("MODEL_PROCTOR_SCRATCH")
        os.environ["MODEL_PROCTOR_SCRATCH"] = self.scratch
        self.echo_script = self._script("echo_stdin", _ECHO_STDIN)
        self.config_path = self._config({
            "test-agent": make_agent(self.echo_script),
        })

    def tearDown(self):
        if self._old_scratch is None:
            os.environ.pop("MODEL_PROCTOR_SCRATCH", None)
        else:
            os.environ["MODEL_PROCTOR_SCRATCH"] = self._old_scratch
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.fixture_dir, ignore_errors=True)

    def _script(self, name, content):
        return make_fixture_script(self.fixture_dir, name, content)

    def _config(self, agents, roots=None, extra=None):
        return make_agents_json(self.tmpdir, agents, roots, extra)

    def _run(self, agent, ws=None, task=None, task_file=None, timeout=None, config=None,
             timeout_wrap=120, resume_from=None, extra_argv=(),
             terminate_request_file=None):
        return run_delegate(
            agent, ws or self.workspace,
            task=task, task_file=task_file, timeout=timeout,
            config_path=config or self.config_path,
            timeout_wrap=timeout_wrap, resume_from=resume_from,
            extra_argv=extra_argv,
            terminate_request_file=terminate_request_file,
        )

    def _assert_result(self, out, err, rc, expected_status, expected_rc=None):
        """Parse one JSON line, assert schema, status, and clean stderr."""
        result = assert_one_json_line(self, out)
        assert_envelope_schema(self, result)
        # Surface the envelope's error field on mismatch: a bare
        # "'internal_error' != 'completed'" in CI hides the CustodyError
        # text that distinguishes a cold WMI start from a real defect
        # (PR #112, run 36264707350 vs 36266718079).
        self.assertEqual(result["status"], expected_status,
                         f"error={result.get('error')!r}")
        if expected_rc is not None:
            self.assertEqual(rc, expected_rc)
        return result


# ---------------------------------------------------------------------------
# Validation tests
# ---------------------------------------------------------------------------

class TestValidation(DelegateTestBase):

    def test_valid_agent(self):
        out, err, rc = self._run("test-agent", task="hello")
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertEqual(err, "")

    def test_unknown_agent(self):
        out, err, rc = self._run("nonexistent", task="hello")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_missing_task(self):
        out, err, rc = self._run("test-agent")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_both_task_sources(self):
        task_file = os.path.join(self.tmpdir, "task.txt")
        with open(task_file, "w") as f:
            f.write("file task")
        out, err, rc = self._run("test-agent", task="cli task", task_file=task_file)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_empty_task(self):
        out, err, rc = self._run("test-agent", task="")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_oversized_task(self):
        big = "x" * 300000
        task_file = os.path.join(self.tmpdir, "bigtask.txt")
        with open(task_file, "w", encoding="utf-8") as f:
            f.write(big)
        out, err, rc = self._run("test-agent", task_file=task_file)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_malformed_timeout(self):
        out, err, rc = self._run("test-agent", task="hello", timeout="abc")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_timeout_below_minimum(self):
        out, err, rc = self._run("test-agent", task="hello", timeout=1)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_timeout_above_maximum(self):
        out, err, rc = self._run("test-agent", task="hello", timeout=500)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_nonexistent_workspace(self):
        out, err, rc = self._run("test-agent", ws=os.path.join(self.tmpdir, "nope"), task="hello")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_workspace_is_file(self):
        filepath = os.path.join(self.tmpdir, "afile.txt")
        with open(filepath, "w") as f:
            f.write("data")
        out, err, rc = self._run("test-agent", ws=filepath, task="hello")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_workspace_outside_roots(self):
        outside_dir = tempfile.mkdtemp(prefix="delegate-outside-")
        try:
            out, err, rc = self._run("test-agent", ws=outside_dir, task="hello")
            self._assert_result(out, err, rc, "invalid", 64)
        finally:
            shutil.rmtree(outside_dir, ignore_errors=True)

    def test_sibling_prefix_bypass(self):
        root = os.path.join(self.tmpdir, "proj")
        evil = os.path.join(self.tmpdir, "proj_evil")
        os.makedirs(root)
        os.makedirs(evil)
        cfg = self._config(
            {"test-agent": make_agent(self.echo_script)},
            roots=[root],
        )
        out, err, rc = self._run("test-agent", ws=evil, task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_symlink_escape(self):
        outside = tempfile.mkdtemp(prefix="delegate-outside-sym-")
        try:
            link_path = os.path.join(self.workspace, "escape_link")
            try:
                os.symlink(outside, link_path)
            except (OSError, NotImplementedError):
                self.skipTest("Cannot create symlinks (privilege required)")
            out, err, rc = self._run("test-agent", ws=link_path, task="hello")
            self._assert_result(out, err, rc, "invalid", 64)
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    @unittest.skipUnless(_IS_WINDOWS, "Junctions are Windows-specific")
    def test_junction_escape(self):
        """Directory junctions need no privilege and are a likely escape vector."""
        outside = tempfile.mkdtemp(prefix="delegate-outside-jct-")
        try:
            junction_path = os.path.join(self.workspace, "escape_junction")
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", junction_path, outside],
                capture_output=True, timeout=10,
            )
            if result.returncode != 0:
                self.skipTest("Cannot create junction")
            out, err, rc = self._run("test-agent", ws=junction_path, task="hello")
            self._assert_result(out, err, rc, "invalid", 64)
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    @unittest.skipUnless(_IS_WINDOWS, "UNC paths are Windows-specific")
    def test_unc_workspace_rejected(self):
        # A UNC path the OS refuses at once is still a UNC path: the validation
        # branch is what this test proves, not the SMB/DNS wait for a host.
        out, err, rc = self._run("test-agent",
                                 ws=r"\\localhost\no-such-share-mp103", task="hello")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_malformed_json_config(self):
        bad_config = os.path.join(self.tmpdir, "bad.json")
        with open(bad_config, "w") as f:
            f.write("{not valid json")
        out, err, rc = self._run("test-agent", task="hello", config=bad_config)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_invalid_config_types(self):
        bad_config = os.path.join(self.tmpdir, "bad_types.json")
        with open(bad_config, "w") as f:
            json.dump({
                "allowed_workspace_roots": "not-a-list",
                "max_task_bytes": 262144,
                "max_timeout_seconds": 7200,
                "default_kill_grace_seconds": 5,
                "max_stdout_bytes": 65536,
                "max_stderr_bytes": 65536,
                "agents": {},
            }, f)
        out, err, rc = self._run("test-agent", task="hello", config=bad_config)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_relative_executable_rejected(self):
        cfg = self._config({
            "test-agent": {
                "command": ["python"],
                "prompt_delivery": "stdin",
                "default_timeout": 30, "minimum_timeout": 5, "maximum_timeout": 300,
                "environment_allowlist": [], "environment": {},
                "required_environment": [], "write_allowed": False,
            },
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_missing_executable(self):
        cfg = self._config({
            "test-agent": {
                "command": ["C:/nonexistent/path/to/cli.exe"],
                "prompt_delivery": "stdin",
                "default_timeout": 30, "minimum_timeout": 5, "maximum_timeout": 300,
                "environment_allowlist": [], "environment": {},
                "required_environment": [], "write_allowed": False,
            },
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_unrelated_agent_missing_executable_does_not_block(self):
        """An invoked valid agent must work even if another configured agent's CLI is gone."""
        cfg = self._config({
            "test-agent": make_agent(self.echo_script),
            "uninstalled-agent": {
                "command": ["C:/nonexistent/path/to/cli.exe"],
                "prompt_delivery": "stdin",
                "default_timeout": 30, "minimum_timeout": 5, "maximum_timeout": 300,
                "environment_allowlist": [], "environment": {},
                "required_environment": [], "write_allowed": False,
            },
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)

    def test_missing_required_environment(self):
        cfg = self._config({
            "test-agent": make_agent(self.echo_script, required_environment=["MISSING_VAR_XYZ"]),
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_nul_in_task_rejected(self):
        task_file = os.path.join(self.tmpdir, "nul_task.txt")
        with open(task_file, "wb") as f:
            f.write(b"hello\x00world")
        out, err, rc = self._run("test-agent", task_file=task_file)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_validation_error_no_task_text(self):
        secret = "THIS_IS_SECRET_TASK_CONTENT_12345"
        out, err, rc = self._run("nonexistent", task=secret)
        result = self._assert_result(out, err, rc, "invalid", 64)
        self.assertNotIn(secret, out)
        self.assertNotIn(secret, err)


# ---------------------------------------------------------------------------
# Config validation unit tests
# ---------------------------------------------------------------------------

class TestConfigValidation(DelegateTestBase):

    def test_nul_in_env_value(self):
        cfg = self._config({
            "test-agent": make_agent(self.echo_script,
                                     environment={"BAD_VAR": "val\x00ue"}),
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_nul_in_delegated_config_path(self):
        """NUL in DELEGATE_CONFIG must be rejected by _resolve_config_path."""
        os.environ["DELEGATE_CONFIG"] = "C:/path\x00bad"
        try:
            with self.assertRaises(delegate.ConfigError):
                delegate.load_config()
        finally:
            os.environ.pop("DELEGATE_CONFIG", None)

    def test_min_gt_max_timeout(self):
        cfg = self._config({
            "test-agent": {
                "command": [sys.executable, self.echo_script],
                "prompt_delivery": "stdin",
                "default_timeout": 30, "minimum_timeout": 100, "maximum_timeout": 50,
                "environment_allowlist": [], "environment": {},
                "required_environment": [], "write_allowed": False,
            },
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_default_outside_range(self):
        cfg = self._config({
            "test-agent": {
                "command": [sys.executable, self.echo_script],
                "prompt_delivery": "stdin",
                "default_timeout": 500, "minimum_timeout": 5, "maximum_timeout": 100,
                "environment_allowlist": [], "environment": {},
                "required_environment": [], "write_allowed": False,
            },
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_huge_grace_rejected(self):
        cfg = self._config(
            {"test-agent": make_agent(self.echo_script)},
            extra={"default_kill_grace_seconds": 120},
        )
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_empty_agents_rejected(self):
        cfg = self._config(
            {"test-agent": make_agent(self.echo_script)},
        )
        # Write a config with empty agents dict
        bad = os.path.join(self.tmpdir, "empty_agents.json")
        with open(bad, "w") as f:
            json.dump({
                "allowed_workspace_roots": [self.tmpdir],
                "max_task_bytes": 262144, "max_timeout_seconds": 7200,
                "default_kill_grace_seconds": 2,
                "max_stdout_bytes": 65536, "max_stderr_bytes": 65536,
                "agents": {},
            }, f)
        out, err, rc = self._run("test-agent", task="hello", config=bad)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_non_string_roots_rejected(self):
        bad = os.path.join(self.tmpdir, "bad_roots.json")
        with open(bad, "w") as f:
            json.dump({
                "allowed_workspace_roots": [123],
                "max_task_bytes": 262144, "max_timeout_seconds": 7200,
                "default_kill_grace_seconds": 2,
                "max_stdout_bytes": 65536, "max_stderr_bytes": 65536,
                "agents": {"test-agent": make_agent(self.echo_script)},
            }, f)
        out, err, rc = self._run("test-agent", task="hello", config=bad)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_default_timeout_exceeds_global_max(self):
        bad = os.path.join(self.tmpdir, "bad_global.json")
        with open(bad, "w") as f:
            json.dump({
                "allowed_workspace_roots": [self.tmpdir],
                "max_task_bytes": 262144, "max_timeout_seconds": 100,
                "default_kill_grace_seconds": 2,
                "max_stdout_bytes": 65536, "max_stderr_bytes": 65536,
                "agents": {"test-agent": {
                    "command": [sys.executable, self.echo_script],
                    "prompt_delivery": "stdin",
                    "default_timeout": 200, "minimum_timeout": 5, "maximum_timeout": 300,
                    "environment_allowlist": [], "environment": {},
                    "required_environment": [], "write_allowed": False,
                }},
            }, f)
        out, err, rc = self._run("test-agent", task="hello", config=bad)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_case_fold_collision_in_env(self):
        cfg = self._config({
            "test-agent": make_agent(self.echo_script,
                                     environment={"FOO": "1", "foo": "2"}),
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_empty_env_name_rejected(self):
        cfg = self._config({
            "test-agent": make_agent(self.echo_script,
                                     environment={"": "val"}),
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_env_name_with_equals_rejected(self):
        cfg = self._config({
            "test-agent": make_agent(self.echo_script,
                                     environment={"BAD=NAME": "val"}),
        })
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)


# ---------------------------------------------------------------------------
# Containment unit tests
# ---------------------------------------------------------------------------

class TestContainment(DelegateTestBase):

    def test_is_unc_variants(self):
        self.assertTrue(delegate._is_unc("\\\\server\\share"))
        self.assertTrue(delegate._is_unc("\\\\?\\UNC\\server\\share"))
        self.assertFalse(delegate._is_unc("\\\\?\\C:" + "\\Users"))
        self.assertFalse(delegate._is_unc("C:\\Users"))

    def test_drive_root_containment(self):
        if not _IS_WINDOWS:
            self.skipTest("Drive-root containment is Windows-specific")
        # root = C:\  →  workspace = C:\Users  should pass
        self.assertTrue(delegate._workspace_contained("C:\\Users\\boris", "C:\\"))
        # root = C:\  →  workspace = D:\Users  should fail
        self.assertFalse(delegate._workspace_contained("D:\\Users\\boris", "C:\\"))
        # root = C:\  →  workspace = C:\  should pass (equality)
        self.assertTrue(delegate._workspace_contained("C:\\", "C:\\"))

    def test_workspace_equals_root(self):
        root = os.path.join(self.tmpdir, "myroot")
        os.makedirs(root)
        cfg = self._config(
            {"test-agent": make_agent(self.echo_script)},
            roots=[root],
        )
        out, err, rc = self._run("test-agent", ws=root, task="hello", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)

    def test_case_insensitive_root_workspace(self):
        """Root .../Proj, workspace .../proj/sub — normcase handles case."""
        root = os.path.join(self.tmpdir, "MyProj")
        sub = os.path.join(root, "sub")
        os.makedirs(sub)
        # Pass workspace as lowercase variant of root
        cfg = self._config(
            {"test-agent": make_agent(self.echo_script)},
            roots=[root],
        )
        out, err, rc = self._run("test-agent", ws=sub, task="hello", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)


# ---------------------------------------------------------------------------
# Execution tests
# ---------------------------------------------------------------------------

class TestExecution(DelegateTestBase):

    def test_stdin_delivery(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello via stdin", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIn("hello via stdin", result["stdout"])
        self.assertEqual(err, "")

    def test_argument_delivery(self):
        echo = self._script("echo_arg", _ECHO_ARG)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="argument")})
        out, err, rc = self._run("test-agent", task="hello via arg", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)
        result = parse_json_result(out)
        self.assertIn("hello via arg", result["stdout"])

    def test_file_delivery(self):
        echo = self._script("echo_file", _ECHO_FILE)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="file")})
        out, err, rc = self._run("test-agent", task="hello via file", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)
        result = parse_json_result(out)
        self.assertIn("hello via file", result["stdout"])

    def test_task_with_spaces_and_unicode(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        task = "Héllo Wörld — espaços múltiplos"
        out, err, rc = self._run("test-agent", task=task, config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIn(task, result["stdout"])

    def test_task_from_file(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        task_file = os.path.join(self.tmpdir, "mytask.txt")
        with open(task_file, "w", encoding="utf-8") as f:
            f.write("task from file content")
        out, err, rc = self._run("test-agent", task_file=task_file, config=cfg)
        self._assert_result(out, err, rc, "completed", 0)
        result = parse_json_result(out)
        self.assertIn("task from file content", result["stdout"])

    def test_task_file_invalid_utf8(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        task_file = os.path.join(self.tmpdir, "bad_utf8.txt")
        with open(task_file, "wb") as f:
            f.write(b"\xff\xfe not valid utf8")
        out, err, rc = self._run("test-agent", task_file=task_file, config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_child_cwd_correct(self):
        cwd_print = self._script("print_cwd", _PRINT_CWD)
        cfg = self._config({"test-agent": make_agent(cwd_print, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)
        result = parse_json_result(out)
        resolved = str(Path(self.workspace).resolve())
        self.assertIn(resolved.replace("/", "\\"), result["stdout"].replace("/", "\\"))

    def test_fixed_args_distinct(self):
        argv_print = self._script("print_argv", _PRINT_ARGV)
        cfg = self._config({
            "test-agent": make_agent(argv_print, prompt_delivery="argument",
                                     extra_args=["--flag1", "--flag2", "value with space"]),
        })
        out, err, rc = self._run("test-agent", task="mytask", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)
        result = parse_json_result(out)
        self.assertIn("--flag1", result["stdout"])
        self.assertIn("--flag2", result["stdout"])
        self.assertIn("value with space", result["stdout"])
        self.assertIn("mytask", result["stdout"])

    def test_shell_false_preserved(self):
        echo = self._script("echo_arg", _ECHO_ARG)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="argument")})
        task = "& echo pwned"
        out, err, rc = self._run("test-agent", task=task, config=cfg)
        self._assert_result(out, err, rc, "completed", 0)
        result = parse_json_result(out)
        self.assertIn("& echo pwned", result["stdout"])

    def test_child_exit_zero(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertEqual(result["child_exit_code"], 0)
        self.assertEqual(err, "")

    def test_child_exit_nonzero(self):
        exit_script = self._script("exit_code", _EXIT_CODE)
        cfg = self._config({
            "test-agent": make_agent(exit_script, prompt_delivery="argument",
                                     extra_args=["3"]),
        })
        out, err, rc = self._run("test-agent", task="irrelevant", config=cfg)
        result = self._assert_result(out, err, rc, "failed", 0)
        self.assertEqual(result["child_exit_code"], 3)


# ---------------------------------------------------------------------------
# Output tests
# ---------------------------------------------------------------------------

class TestOutput(DelegateTestBase):

    def test_exactly_one_json_completed(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = assert_one_json_line(self, out)
        assert_envelope_schema(self, result)

    def test_exactly_one_json_invalid(self):
        out, err, rc = self._run("nonexistent", task="hello")
        assert_one_json_line(self, out)

    def test_stderr_empty_on_happy_path(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self.assertEqual(err, "")

    def test_independent_stdout_stderr(self):
        dual = self._script("dual_output", _DUAL_OUTPUT)
        cfg = self._config({"test-agent": make_agent(dual, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIn("STDOUT_LINE", result["stdout"])
        self.assertNotIn("STDERR_LINE", result["stdout"])
        self.assertIn("STDERR_LINE", result["stderr"])
        self.assertNotIn("STDOUT_LINE", result["stderr"])

    def test_full_logs_written(self):
        dual = self._script("dual_output", _DUAL_OUTPUT)
        cfg = self._config({"test-agent": make_agent(dual, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = parse_json_result(out)
        stdout_log = os.path.join(result["run_dir"], "stdout.log")
        stderr_log = os.path.join(result["run_dir"], "stderr.log")
        with open(stdout_log, "rb") as f:
            self.assertIn(b"STDOUT_LINE", f.read())
        with open(stderr_log, "rb") as f:
            self.assertIn(b"STDERR_LINE", f.read())

    def test_bounded_tail_oversized(self):
        large = self._script("large_output", _LARGE_OUTPUT)
        cfg = self._config({
            "test-agent": make_agent(large, prompt_delivery="stdin"),
        }, extra={"max_stdout_bytes": 1024})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertTrue(result["stdout_truncated"])

    def test_stderr_truncation(self):
        large_err = self._script("large_stderr", _LARGE_STDERR)
        cfg = self._config({
            "test-agent": make_agent(large_err, prompt_delivery="stdin"),
        }, extra={"max_stderr_bytes": 1024})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertTrue(result["stderr_truncated"])

    def test_truncation_flags_false_for_small(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="small", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertFalse(result["stdout_truncated"])
        self.assertFalse(result["stderr_truncated"])

    def test_log_truncation_flags(self):
        """Disk-log cap (max_log_bytes) exceeded → *_log_truncated True in the envelope."""
        large = self._script("large_output_log", _LARGE_OUTPUT)
        large_err = self._script("large_stderr_log", _LARGE_STDERR)
        cfg = self._config({
            "a": make_agent(large, prompt_delivery="stdin"),
            "b": make_agent(large_err, prompt_delivery="stdin"),
        }, extra={"max_log_bytes": 1024})
        out, err, rc = self._run("a", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertTrue(result["stdout_log_truncated"])
        self.assertFalse(result["stderr_log_truncated"])
        # The disk log is capped even though the tail keeps filling.
        with open(os.path.join(result["run_dir"], "stdout.log"), "rb") as f:
            self.assertEqual(len(f.read()), 1024)
        out, err, rc = self._run("b", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertTrue(result["stderr_log_truncated"])
        self.assertFalse(result["stdout_log_truncated"])

    def test_log_truncation_flags_false_when_within_cap(self):
        echo = self._script("echo_stdin_log", _ECHO_STDIN)
        cfg = self._config({
            "test-agent": make_agent(echo, prompt_delivery="stdin"),
        }, extra={"max_log_bytes": 1024})
        out, err, rc = self._run("test-agent", task="small", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertFalse(result["stdout_log_truncated"])
        self.assertFalse(result["stderr_log_truncated"])

    def test_invalid_utf8_replacement(self):
        inv = self._script("invalid_utf8", _INVALID_UTF8)
        cfg = self._config({"test-agent": make_agent(inv, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIn("\ufffd", result["stdout"])

    def test_large_output_no_deadlock(self):
        large = self._script("large_output", _LARGE_OUTPUT)
        cfg = self._config({"test-agent": make_agent(large, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertTrue(result["stdout_truncated"])

    def test_envelope_schema(self):
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = parse_json_result(out)
        assert_envelope_schema(self, result)
        self.assertEqual(result["schema_version"], 1)


# ---------------------------------------------------------------------------
# Environment tests
# ---------------------------------------------------------------------------

class TestEnvironment(DelegateTestBase):

    def setUp(self):
        super().setUp()
        os.environ["DELEGATE_TEST_ALLOWED"] = "allowed_value"
        os.environ["DELEGATE_TEST_DISALLOWED"] = "disallowed_value"
        self.addCleanup(os.environ.pop, "DELEGATE_TEST_ALLOWED", None)
        self.addCleanup(os.environ.pop, "DELEGATE_TEST_DISALLOWED", None)

    def test_only_allowlisted_vars_inherited(self):
        env_print = self._script("print_env", _PRINT_ENV)
        cfg = self._config({
            "test-agent": make_agent(env_print, prompt_delivery="stdin",
                                     environment_allowlist=["DELEGATE_TEST_ALLOWED", "PATH"]),
        })
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIn("DELEGATE_TEST_ALLOWED=allowed_value", result["stdout"])
        self.assertNotIn("DELEGATE_TEST_DISALLOWED", result["stdout"])

    def test_fixed_env_added(self):
        env_print = self._script("print_env", _PRINT_ENV)
        cfg = self._config({
            "test-agent": make_agent(env_print, prompt_delivery="stdin",
                                     environment={"FIXED_VAR_123": "fixed_value"}),
        })
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIn("FIXED_VAR_123=fixed_value", result["stdout"])

    def test_disallowed_var_absent(self):
        env_print = self._script("print_env", _PRINT_ENV)
        cfg = self._config({
            "test-agent": make_agent(env_print, prompt_delivery="stdin",
                                     environment_allowlist=["PATH"]),
        })
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertNotIn("DELEGATE_TEST_DISALLOWED", result["stdout"])
        self.assertNotIn("DELEGATE_TEST_ALLOWED", result["stdout"])


# ---------------------------------------------------------------------------
# Lifecycle tests
# ---------------------------------------------------------------------------

class TestLifecycle(DelegateTestBase):

    def test_timeout_status_and_exit(self):
        sleeper = self._script("sleeper", _PID_SLEEPER)
        pid_file = os.path.join(self.workspace, "sleeper_pid.txt")
        cfg = self._config({
            "test-agent": make_agent(sleeper, prompt_delivery="argument",
                                     extra_args=[pid_file],
                                     default_timeout=3, minimum_timeout=1, maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 1})
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        wall = time.monotonic() - t0
        result = self._assert_result(out, err, rc, "timeout", 124)
        self.assertIsNone(result["child_exit_code"])
        # Wall clock: timeout + grace + overhead, bounded
        self.assertLess(wall, 20)

    def test_child_killed_on_timeout(self):
        sleeper = self._script("sleeper2", _PID_SLEEPER)
        pid_file = os.path.join(self.workspace, "child_pid.txt")
        cfg = self._config({
            "test-agent": make_agent(sleeper, prompt_delivery="argument",
                                     extra_args=[pid_file],
                                     default_timeout=3, minimum_timeout=1, maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 2})
        out, err, rc = self._run("test-agent", task="ignored", config=cfg)
        self._assert_result(out, err, rc, "timeout", 124)
        with open(pid_file, "r") as f:
            child_pid = int(f.read().strip())
        self.assertTrue(wait_until_dead(child_pid),
                        f"Child PID {child_pid} still alive after timeout")

    def test_grandchild_killed(self):
        """Mandatory: grandchild spawned by child must be killed on timeout."""
        spawner = self._script("spawner", _GRANDCHILD_SPAWNER)
        cfg = self._config({
            "test-agent": make_agent(spawner, prompt_delivery="argument",
                                     default_timeout=8, minimum_timeout=1, maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 1})
        gc_pid_file = os.path.join(self.workspace, "gc_pid.txt")
        out, err, rc = self._run("test-agent", task=gc_pid_file, config=cfg)
        self._assert_result(out, err, rc, "timeout", 124)
        self.assertTrue(os.path.exists(gc_pid_file), "Grandchild PID file not created")
        with open(gc_pid_file, "r") as f:
            gc_pid = int(f.read().strip())
        self.assertTrue(wait_until_dead(gc_pid),
                        f"Grandchild PID {gc_pid} still alive after kill sequence")

    def test_grandchild_pipe_inherit(self):
        """Grandchild inheriting the stdout pipe — wrapper must still return one JSON envelope."""
        spawner = self._script("gc_pipe", _GRANDCHILD_PIPE_INHERIT)
        cfg = self._config({
            "test-agent": make_agent(spawner, prompt_delivery="argument",
                                     default_timeout=5, minimum_timeout=1, maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 1})
        gc_pid_file = os.path.join(self.workspace, "gc_pipe_pid.txt")
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task=gc_pid_file, config=cfg,
                                 timeout_wrap=60)
        wall = time.monotonic() - t0
        # Must return exactly one JSON envelope (timeout status)
        result = self._assert_result(out, err, rc, "timeout", 124)
        # Wall clock bounded
        self.assertLess(wall, 30)
        # Grandchild must be dead
        if os.path.exists(gc_pid_file):
            with open(gc_pid_file, "r") as f:
                gc_pid = int(f.read().strip())
            self.assertTrue(wait_until_dead(gc_pid),
                            f"Grandchild PID {gc_pid} still alive")

    def test_stdin_thread_nonreading_child(self):
        """Regression: ~200KB task, child never reads stdin, sleeps long → timeout."""
        no_read = self._script("no_read", _NO_READ_STDIN_SLEEP)
        cfg = self._config({
            "test-agent": make_agent(no_read, prompt_delivery="stdin",
                                     default_timeout=2, minimum_timeout=1, maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 1})
        # Use task-file because 200KB exceeds Windows command-line length limits.
        task_file = os.path.join(self.tmpdir, "big_stdin_task.txt")
        with open(task_file, "w", encoding="utf-8") as f:
            f.write("x" * 200000)
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task_file=task_file, config=cfg)
        wall = time.monotonic() - t0
        self._assert_result(out, err, rc, "timeout", 124)
        self.assertLess(wall, 20)

    def test_job_warning_false_on_happy_path(self):
        """Catch the get_last_error blocker: job_warning must be False on a normal run."""
        if not _IS_WINDOWS:
            self.skipTest("Job Objects are Windows-specific")
        echo = self._script("echo_stdin", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertFalse(result["job_warning"],
                         "job_warning is True — Job Object creation/assignment failed")

    def test_run_dir_has_acl_warning_field(self):
        echo = self._script("echo_stdin2", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = parse_json_result(out)
        self.assertIn("acl_warning", result)
        self.assertIsInstance(result["acl_warning"], bool)

    def test_json_has_run_dir(self):
        echo = self._script("echo_stdin3", _ECHO_STDIN)
        cfg = self._config({"test-agent": make_agent(echo, prompt_delivery="stdin")})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = parse_json_result(out)
        self.assertIsNotNone(result["run_dir"])
        self.assertTrue(os.path.isdir(result["run_dir"]))

    def test_internal_error_behavioral(self):
        """Force an internal_error via monkeypatch and assert correct result + exit 70.

        We call run_delegate in-process (not as a subprocess) so the monkeypatch
        is visible. run_delegate returns (result_dict, exit_code) without writing
        to stdout — we verify the return values directly.
        """
        original = delegate.tempfile.mkdtemp

        def fail_mkstemp(*a, **kw):
            raise OSError("forced failure for test")

        delegate.tempfile.mkdtemp = fail_mkstemp
        try:
            class FakeArgs:
                agent = "test-agent"
                workspace = self.workspace
                task = "hello"
                task_file = None
                timeout = None
                # The real argparse namespace always carries these; a stub that
                # omits them made the failure path an AttributeError instead of
                # the forced OSError this test is about.
                child_home = None
                dispatch_id = None
            os.environ["DELEGATE_CONFIG"] = self.config_path
            result, exit_code = delegate.run_delegate(FakeArgs())
            self.assertEqual(result["status"], "internal_error")
            self.assertEqual(exit_code, 70)
            self.assertEqual(result["error"], "OSError")
        finally:
            delegate.tempfile.mkdtemp = original
            os.environ.pop("DELEGATE_CONFIG", None)


# ---------------------------------------------------------------------------
# Session resume tests
# ---------------------------------------------------------------------------

class TestResume(DelegateTestBase):

    def _agent_with_resume(self, script, **kw):
        agent = make_agent(script, **kw)
        agent["resume_args"] = ["-X", "sessionid={session_id}"]
        return agent

    # --- resume_args config validation ---

    def test_resume_args_not_a_list(self):
        agent = make_agent(self.echo_script)
        agent["resume_args"] = "-r {session_id}"
        cfg = self._config({"test-agent": agent})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_resume_args_non_string_entry(self):
        agent = make_agent(self.echo_script)
        agent["resume_args"] = ["-r", 123]
        cfg = self._config({"test-agent": agent})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_resume_args_missing_placeholder(self):
        agent = make_agent(self.echo_script)
        agent["resume_args"] = ["-r", "session_fixed"]
        cfg = self._config({"test-agent": agent})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_resume_args_multiple_placeholders(self):
        agent = make_agent(self.echo_script)
        agent["resume_args"] = ["{session_id}", "{session_id}"]
        cfg = self._config({"test-agent": agent})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    def test_resume_args_nul_rejected(self):
        agent = make_agent(self.echo_script)
        agent["resume_args"] = ["-r\x00", "{session_id}"]
        cfg = self._config({"test-agent": agent})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    # --- --resume-from input validation ---

    def test_resume_from_agent_without_resume_args(self):
        """--resume-from against an agent without resume_args must fail closed."""
        out, err, rc = self._run("test-agent", task="hello", resume_from="session_abc123")
        self._assert_result(out, err, rc, "invalid", 64)

    def test_resume_from_bad_chars(self):
        agent = self._agent_with_resume(self.echo_script)
        cfg = self._config({"test-agent": agent})
        for bad in ("session_abc; rm -rf", "with space", "slash/id", "quote\"id"):
            out, err, rc = self._run("test-agent", task="hello", config=cfg,
                                     resume_from=bad)
            self._assert_result(out, err, rc, "invalid", 64)

    def test_resume_from_empty(self):
        agent = self._agent_with_resume(self.echo_script)
        cfg = self._config({"test-agent": agent})
        out, err, rc = self._run("test-agent", task="hello", config=cfg, resume_from="")
        self._assert_result(out, err, rc, "invalid", 64)

    # --- happy path: substituted args land right after the executable ---

    def test_resume_args_substituted_and_ordered(self):
        script = self._script("resume_echo", _RESUME_ECHO)
        agent = self._agent_with_resume(script, prompt_delivery="argument",
                                        extra_args=["--fixed"])
        cfg = self._config({"test-agent": agent})
        out, err, rc = self._run("test-agent", task="mytask", config=cfg,
                                 resume_from="session_abc123")
        result = self._assert_result(out, err, rc, "completed", 0)
        lines = result["stdout"].strip().splitlines()
        child_argv = ast.literal_eval(lines[0])
        xoptions = ast.literal_eval(lines[1])
        # -X was consumed by the interpreter → it sat before the script name,
        # i.e. immediately after the executable; fixed args and task are intact.
        self.assertEqual(child_argv, [script, "--fixed", "mytask"])
        self.assertEqual(xoptions, {"sessionid": "session_abc123"})

    # --- child_session_id envelope field ---

    def test_child_session_id_captured(self):
        script = self._script("session_footer", _SESSION_FOOTER)
        cfg = self._config({"test-agent": make_agent(script)})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertEqual(result["child_session_id"], "session_abc123")

    def test_child_session_id_null_when_absent(self):
        out, err, rc = self._run("test-agent", task="hello")
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIsNone(result["child_session_id"])


# ---------------------------------------------------------------------------
# CLI contract tests
# ---------------------------------------------------------------------------

class TestCLIContract(DelegateTestBase):

    def test_help_exits_zero_no_json(self):
        """--help must print help text only, no JSON envelope, exit 0."""
        proc = subprocess.run(
            [sys.executable, str(_DELEGATE_DIR / "delegate.py"), "--help"],
            capture_output=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0)
        stdout = proc.stdout.decode("utf-8", errors="replace")
        self.assertNotIn("{", stdout)  # no JSON

    def test_completed_and_failed_both_exit_zero(self):
        """By design, both completed and failed map to exit 0 (JSON is authoritative)."""
        echo = self._script("echo_stdin", _ECHO_STDIN)
        exit_script = self._script("exit_code", _EXIT_CODE)
        # Use separate config files so they don't overwrite each other.
        cfg_echo = os.path.join(self.tmpdir, "cfg_echo.json")
        with open(cfg_echo, "w") as f:
            json.dump({
                "allowed_workspace_roots": [self.tmpdir],
                "max_task_bytes": 262144, "max_timeout_seconds": 7200,
                "default_kill_grace_seconds": 2,
                "max_stdout_bytes": 65536, "max_stderr_bytes": 65536,
                "agents": {"a": make_agent(echo, prompt_delivery="stdin")},
            }, f)
        cfg_exit = os.path.join(self.tmpdir, "cfg_exit.json")
        with open(cfg_exit, "w") as f:
            json.dump({
                "allowed_workspace_roots": [self.tmpdir],
                "max_task_bytes": 262144, "max_timeout_seconds": 7200,
                "default_kill_grace_seconds": 2,
                "max_stdout_bytes": 65536, "max_stderr_bytes": 65536,
                "agents": {"b": make_agent(exit_script, prompt_delivery="argument",
                                          extra_args=["7"])},
            }, f)
        _, _, rc1 = self._run("a", task="hi", config=cfg_echo)
        self.assertEqual(rc1, 0)
        _, _, rc2 = self._run("b", task="irrelevant", config=cfg_exit)
        self.assertEqual(rc2, 0)


def parse_json_result(stdout_text):
    lines = stdout_text.strip().split("\n")
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# TOOL-013: per-dispatch KIMI_CODE_HOME isolation (issue #31)
# ---------------------------------------------------------------------------

_PRINT_KIMI_HOME = (
    "import os\n"
    "import sys\n"
    "sys.stdin.read()\n"
    "print(os.environ.get('KIMI_CODE_HOME', ''))\n"
)


class TestHomeIsolation(DelegateTestBase):
    """Every dispatch gets a seeded, isolated KIMI_CODE_HOME; the envelope
    reports it as child_home; the caller owns cleanup."""

    def setUp(self):
        super().setUp()
        self.home_script = self._script("print_kimi_home", _PRINT_KIMI_HOME)
        # Fake source home with config + credentials to seed from.
        self.src_home = os.path.join(self.tmpdir, "src-home")
        os.makedirs(os.path.join(self.src_home, "credentials"))
        with open(os.path.join(self.src_home, "config.toml"), "w") as f:
            f.write('default_model = "test"\n')
        with open(os.path.join(self.src_home, "credentials", "cred.json"), "w") as f:
            f.write("{}")
        self._old_home = os.environ.get("KIMI_CODE_HOME")
        self._old_noiso = os.environ.get("DELEGATE_NO_HOME_ISOLATION")
        os.environ["KIMI_CODE_HOME"] = self.src_home
        os.environ.pop("DELEGATE_NO_HOME_ISOLATION", None)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("KIMI_CODE_HOME", None)
        else:
            os.environ["KIMI_CODE_HOME"] = self._old_home
        if self._old_noiso is None:
            os.environ.pop("DELEGATE_NO_HOME_ISOLATION", None)
        else:
            os.environ["DELEGATE_NO_HOME_ISOLATION"] = self._old_noiso
        super().tearDown()

    def _run_home(self, agent_name="home-agent", extra_argv=()):
        cfg = self._config({agent_name: make_agent(self.home_script)})
        out, err, rc = self._run(agent_name, task="hi", config=cfg,
                                 extra_argv=extra_argv)
        return self._assert_result(out, err, rc, "completed", 0)

    def test_isolated_seeded_home(self):
        result = self._run_home()
        child_home = result["child_home"]
        self.assertIsNotNone(child_home)
        # Child saw the isolated home, not the source.
        self.assertEqual(result["stdout"].strip(), child_home)
        self.assertNotEqual(os.path.normcase(child_home),
                            os.path.normcase(self.src_home))
        # #115: under the structured scratch root, never the system %TEMP%
        # (the suite's own root is hermetic; see TestScratchRoot for the
        # no-%TEMP%-writes assertion).
        self.assertTrue(child_home.startswith(
            os.path.join(self.scratch, "homes", "delegate-kimi-home-")))
        # Seeded with the operator's non-secret config; STO-4: the operator's
        # credentials are NOT copied into a child home (see TestCredentialSeed).
        self.assertTrue(os.path.isfile(os.path.join(child_home, "config.toml")))
        self.assertFalse(os.path.isdir(os.path.join(child_home, "credentials")))
        with open(os.path.join(child_home, "home-seed.json"), encoding="utf-8") as f:
            record = json.load(f)
        self.assertFalse(record["credentials_copied"])

    def test_home_is_named_for_the_dispatch_id(self):
        """#115: with a dispatch id the home path is deterministic, so a
        caller can match a home to its dispatch and sweep it by id."""
        result = self._run_home(extra_argv=["--dispatch-id", "d-115"])
        self.assertEqual(result["child_home"],
                         os.path.join(self.scratch, "homes", "d-115"))
        self.assertEqual(result["run_dir"],
                         os.path.join(self.scratch, "runs", "d-115"))

    def test_dispatch_id_cannot_escape_the_scratch_root(self):
        """A dispatch id becomes a path component; a traversal attempt must
        not write outside the root."""
        result = self._run_home(extra_argv=["--dispatch-id", "..\\..\\evil"])
        child_home = result["child_home"]
        self.assertTrue(child_home.startswith(
            os.path.join(self.scratch, "homes", "delegate-kimi-home-")),
            child_home)
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "evil")))

    def test_isolation_opt_out(self):
        os.environ["DELEGATE_NO_HOME_ISOLATION"] = "1"
        result = self._run_home()
        self.assertIsNone(result["child_home"])
        # No injection, and KIMI_CODE_HOME is not in the agent's allowlist,
        # so the child sees nothing (environment isolation governs inheritance).
        self.assertEqual(result["stdout"].strip(), "")


class TestScratchRoot(DelegateTestBase):
    """#115: run dirs and homes live under one structured root, and nothing
    this wrapper creates lands in the system %TEMP% any more."""

    _TEMP_PATTERNS = ("delegate-*", "delegate-kimi-home-*")

    def _temp_snapshot(self):
        found = set()
        for pattern in self._TEMP_PATTERNS:
            found.update(glob.glob(os.path.join(tempfile.gettempdir(), pattern)))
        return found

    def test_run_dir_under_scratch_root(self):
        out, err, rc = self._run("test-agent", task="hello")
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertTrue(result["run_dir"].startswith(
            os.path.join(self.scratch, "runs", "delegate-")), result["run_dir"])
        self.assertTrue(os.path.isdir(result["run_dir"]))

    def test_nothing_lands_in_system_temp(self):
        before = self._temp_snapshot()
        out, err, rc = self._run("test-agent", task="hello")
        self._assert_result(out, err, rc, "completed", 0)
        self.assertEqual(self._temp_snapshot() - before, set())

    def test_scratch_root_env_override(self):
        self.assertEqual(delegate.scratch_root(), self.scratch)
        os.environ.pop("MODEL_PROCTOR_SCRATCH")
        self.assertEqual(delegate.scratch_root(), delegate._DEFAULT_SCRATCH_ROOT)

    def test_default_root_is_the_policy_path(self):
        """The default is workstation policy, not the system temp dir."""
        if not _IS_WINDOWS:
            self.skipTest("the scratch-root default is Windows workstation policy")
        self.assertEqual(delegate._DEFAULT_SCRATCH_ROOT,
                         r"C:\Dev\scratch\model-proctor")

    def test_unusable_dispatch_id_falls_back_to_mkdtemp(self):
        for bad in ("", "..", ".", "a/b", "a\\b", "x" * 65):
            path = delegate.scratch_dir("homes", "delegate-kimi-home-", bad)
            self.assertTrue(path.startswith(
                os.path.join(self.scratch, "homes", "delegate-kimi-home-")),
                f"{bad!r} -> {path}")
            shutil.rmtree(path, ignore_errors=True)


class TestStallGuardLifecycle(DelegateTestBase):
    """TOOL-035 (#106): condition-based kill predicate, end to end."""

    _SG = {"enabled": True, "heartbeat_stale_after_s": 1,
           "capture_interval_s": 1, "capture_timeout_s": 2,
           "max_extensions": 1}

    def _sg_config(self, script, **policy_overrides):
        sg = dict(self._SG)
        sg.update(policy_overrides)
        return self._config({
            "test-agent": make_agent(script, prompt_delivery="argument",
                                     default_timeout=3, minimum_timeout=1,
                                     maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 1, "stall_guard": sg})

    def test_condition_met_stall_kills_with_evidence(self):
        wedged = self._script("sg_wedged", _STALL_GUARD_WEDGED)
        cfg = self._sg_config(wedged)
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task="ignored", config=cfg,
                                 timeout_wrap=90)
        wall = time.monotonic() - t0
        result = self._assert_result(out, err, rc, "timeout", 124)
        self.assertEqual(result["error"], "condition_met_stall")
        ev = result["kill_evidence"]
        self.assertEqual(ev["kill_reason"], "condition_met_stall")
        self.assertEqual(ev["predicate"],
                         {"heartbeat_stale": True, "progress_flat": True,
                          "stacks_identical": True, "abstain": None})
        sigs = [c["signature"] for c in ev["stack_captures"]]
        self.assertEqual(len(sigs), 2)
        self.assertEqual(sigs[0], sigs[1])
        self.assertLess(wall, 45)

    def test_progressing_child_dies_only_by_documented_backstop(self):
        progressing = self._script("sg_progressing", _STALL_GUARD_PROGRESSING)
        cfg = self._sg_config(progressing)
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task="ignored", config=cfg,
                                 timeout_wrap=90)
        wall = time.monotonic() - t0
        result = self._assert_result(out, err, rc, "timeout", 124)
        self.assertEqual(result["error"], "wall_clock_backstop")
        ev = result["kill_evidence"]
        self.assertEqual(ev["kill_reason"], "wall_clock_backstop")
        self.assertFalse(ev["predicate"]["heartbeat_stale"])
        self.assertFalse(ev["predicate"]["progress_flat"])
        self.assertIsNone(ev["predicate"]["abstain"])
        self.assertEqual(ev["extensions_used"], 1)
        self.assertLess(wall, 45)

    def test_unobservable_legacy_child_backstops_with_abstain(self):
        sleeper = self._script("sg_legacy", _PID_SLEEPER)
        pid_file = os.path.join(self.workspace, "legacy_pid.txt")
        cfg = self._config({
            "test-agent": make_agent(sleeper, prompt_delivery="argument",
                                     extra_args=[pid_file],
                                     default_timeout=3, minimum_timeout=1,
                                     maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 1,
                  "stall_guard": dict(self._SG)})
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task="ignored", config=cfg,
                                 timeout_wrap=90)
        wall = time.monotonic() - t0
        result = self._assert_result(out, err, rc, "timeout", 124)
        self.assertEqual(result["error"], "wall_clock_backstop")
        self.assertEqual(result["kill_evidence"]["predicate"]["abstain"],
                         "unobservable_payload")
        self.assertLess(wall, 45)

    def test_stall_guard_disabled_preserves_legacy_timeout(self):
        sleeper = self._script("sg_off", _PID_SLEEPER)
        pid_file = os.path.join(self.workspace, "off_pid.txt")
        cfg = self._config({
            "test-agent": make_agent(sleeper, prompt_delivery="argument",
                                     extra_args=[pid_file],
                                     default_timeout=3, minimum_timeout=1,
                                     maximum_timeout=300),
        }, extra={"default_kill_grace_seconds": 1})
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task="ignored", config=cfg,
                                 timeout_wrap=60)
        wall = time.monotonic() - t0
        result = self._assert_result(out, err, rc, "timeout", 124)
        self.assertIsNone(result["error"])
        self.assertIsNone(result["kill_evidence"])
        # No ladder: bounded by timeout + grace + overhead, as before.
        self.assertLess(wall, 20)

    def test_child_exiting_mid_ladder_reports_completed(self):
        # Heartbeats go stale (predicate would arm), but the child exits
        # during the ladder's first interval wait -> completed, never a kill.
        script = self._script("sg_race", _STALL_GUARD_WEDGED.replace(
            "while True:", "time.sleep(4)\nimport sys; sys.exit(0)\nwhile False:", 1))
        cfg = self._sg_config(script)
        out, err, rc = self._run("test-agent", task="ignored", config=cfg,
                                 timeout_wrap=90)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertIsNone(result["kill_evidence"])


# ---------------------------------------------------------------------------
# STO-4: no credential seeding, a scanned detach spec, pinned skills (RUN-4)
# ---------------------------------------------------------------------------

_SYNTHETIC_KEY = ("".join(["s", "k", "-", "live", "-"])
                  + "0123456789abcdef0123456789abcdef")


def load_delegate_module():
    import importlib.util
    path = _DELEGATE_DIR / "delegate.py"
    spec = importlib.util.spec_from_file_location("_delegate_s1b_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCredentialSeed(DelegateTestBase):
    """STO-4: the operator's credentials stay out of a child home."""

    def setUp(self):
        super().setUp()
        self.src_home = os.path.join(self.tmpdir, "src-home")
        os.makedirs(os.path.join(self.src_home, "credentials"))
        with open(os.path.join(self.src_home, "config.toml"), "w") as f:
            f.write('default_model = "test"\n')
        with open(os.path.join(self.src_home, "credentials", "cred.json"), "w") as f:
            json.dump({"token": _SYNTHETIC_KEY}, f)
        self._old_home = os.environ.get("KIMI_CODE_HOME")
        self._old_noiso = os.environ.get("DELEGATE_NO_HOME_ISOLATION")
        os.environ["KIMI_CODE_HOME"] = self.src_home
        os.environ.pop("DELEGATE_NO_HOME_ISOLATION", None)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("KIMI_CODE_HOME", None)
        else:
            os.environ["KIMI_CODE_HOME"] = self._old_home
        if self._old_noiso is None:
            os.environ.pop("DELEGATE_NO_HOME_ISOLATION", None)
        else:
            os.environ["DELEGATE_NO_HOME_ISOLATION"] = self._old_noiso
        super().tearDown()

    def _home_agent(self):
        cfg = self._config({"home-agent": make_agent(
            self._script("print_kimi_home", _PRINT_KIMI_HOME))})
        out, err, rc = self._run("home-agent", task="hi", config=cfg)
        return self._assert_result(out, err, rc, "completed", 0)

    def test_credentials_are_not_copied(self):
        child_home = self._home_agent()["child_home"]
        self.assertFalse(os.path.isdir(os.path.join(child_home, "credentials")))
        for dirpath, _dirs, files in os.walk(child_home):
            for name in files:
                with open(os.path.join(dirpath, name), "rb") as f:
                    self.assertNotIn(_SYNTHETIC_KEY.encode(), f.read(), name)

    def test_the_seed_records_that_credentials_were_left_out(self):
        child_home = self._home_agent()["child_home"]
        with open(os.path.join(child_home, "home-seed.json"), encoding="utf-8") as f:
            record = json.load(f)
        self.assertFalse(record["credentials_copied"])
        self.assertIn("config.toml", record["seeded"])
        self.assertIn("STO-4", record["reason"])


class TestDetachSpecEnv(unittest.TestCase):
    """STO-4: the child env is scanned before detach_spec.json is written."""

    def setUp(self):
        import tempfile
        self.mod = load_delegate_module()
        self.tmp = tempfile.mkdtemp(prefix="delegate-spec-")
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(self.run_dir)
        self.spec_path = os.path.join(self.run_dir, "detach_spec.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_secret_in_the_child_env_refuses_the_detached_dispatch(self):
        env = {"PATH": "C:\\Windows", "PROVIDER_KEY": _SYNTHETIC_KEY}
        with self.assertRaises(self.mod.SecretInChildEnv) as ctx:
            self.mod.build_detach_spec(["python"], self.tmp, env, self.run_dir)
        self.assertIn("PROVIDER_KEY", str(ctx.exception))
        self.assertNotIn(_SYNTHETIC_KEY, str(ctx.exception))

    def test_a_credential_shaped_name_is_never_persisted(self):
        """KIMI_API_KEY=<42 random alnum> passes every prefix rule: the name
        alone must withhold it (round-3 blocker)."""
        import string
        value = "".join((string.ascii_letters * 2)[i] for i in range(42))
        env = {"PATH": "C:\\Windows", "KIMI_API_KEY": value}
        with self.assertRaises(self.mod.SecretInChildEnv) as ctx:
            self.mod.build_detach_spec(["python"], self.tmp, env, self.run_dir)
        self.assertIn("KIMI_API_KEY", str(ctx.exception))
        self.assertIn("env_not_persisted", str(ctx.exception))
        self.assertNotIn(value, str(ctx.exception))

    def test_a_secret_value_under_a_harmless_name_is_not_persisted(self):
        env = {"PATH": "C:\\Windows", "DELIVERY_HINT": "k " + _SYNTHETIC_KEY}
        with self.assertRaises(self.mod.SecretInChildEnv) as ctx:
            self.mod.build_detach_spec(["python"], self.tmp, env, self.run_dir)
        self.assertIn("DELIVERY_HINT", str(ctx.exception))
        self.assertIn("openai-style-key", str(ctx.exception))
        self.assertNotIn(_SYNTHETIC_KEY, str(ctx.exception))

    def test_the_spec_carries_only_writable_names(self):
        env = {"PATH": "C:\\Windows", "KIMI_CODE_HOME": "C:\\home",
               "DELEGATE_DISPATCH_ID": "d-1", "PROCTOR_CHILD": "1"}
        spec = self.mod.build_detach_spec(["python"], self.tmp, env, self.run_dir)
        self.assertEqual(spec["env"], env)
        self.assertEqual(spec["env_withheld"], [])
        self.assertEqual(sorted(spec["env"]), sorted(env))

    def test_the_spec_is_never_written_with_a_secret(self):
        env = {"PATH": "C:\\Windows", "PROVIDER_KEY": _SYNTHETIC_KEY}
        try:
            spec = self.mod.build_detach_spec(["python"], self.tmp, env, self.run_dir)
            self.mod.write_detach_spec(self.spec_path, spec)
        except self.mod.SecretInChildEnv:
            pass
        self.assertFalse(os.path.exists(self.spec_path))

    def test_a_clean_env_writes_the_spec(self):
        env = {"PATH": "C:\\Windows", "KIMI_CODE_HOME": "C:\\home"}
        spec = self.mod.build_detach_spec(["python"], self.tmp, env, self.run_dir)
        self.mod.write_detach_spec(self.spec_path, spec)
        with open(self.spec_path, encoding="utf-8") as f:
            written = json.load(f)
        self.assertEqual(written["env"], env)
        self.assertEqual(written["env_withheld"], [])
        self.assertEqual(written["argv"], ["python"])
        self.assertNotIn(_SYNTHETIC_KEY, json.dumps(written))


class TestChildHomeRouting(DelegateTestBase):
    """STO-1: a --child-home is a write path and is routed through paths."""

    def test_a_child_home_outside_the_scratch_class_is_refused(self):
        home = os.path.join(self.tmpdir, "outside-home")
        os.makedirs(home)
        cfg = self._config({"home-agent": make_agent(
            self._script("print_kimi_home", _PRINT_KIMI_HOME))})
        out, err, rc = self._run("home-agent", task="hi", config=cfg,
                                 extra_argv=["--child-home", home])
        result = self._assert_result(out, err, rc, "invalid", 64)
        self.assertIn("out_of_scratch", result["error"])
        self.assertEqual(os.listdir(home), [], "the outside home was written to")

    def test_a_child_home_inside_the_scratch_class_is_used(self):
        home = os.path.join(self.scratch, "retained-home")
        os.makedirs(home)
        with open(os.path.join(home, "keep.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        cfg = self._config({"home-agent": make_agent(
            self._script("print_kimi_home", _PRINT_KIMI_HOME))})
        out, err, rc = self._run("home-agent", task="hi", config=cfg,
                                 extra_argv=["--child-home", home])
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertEqual(os.path.normcase(result["child_home"]),
                         os.path.normcase(home))


class TestSkillPinsAbsent(DelegateTestBase):
    """RUN-4: a machine without the plugin (CI) still dispatches, and says so.

    The launch gate is RUN-1's preflight, not this wrapper; the home record is
    where a reader sees that no skills were pinned.
    """

    def test_a_machine_without_the_plugin_dispatches_without_pins(self):
        skills_root = os.path.join(self.tmpdir, "no-skills")
        os.makedirs(skills_root)
        old = os.environ.get("BVH_PATH_SKILLS")
        os.environ["BVH_PATH_SKILLS"] = skills_root
        try:
            cfg = self._config({"pinless": make_agent(
                self._script("print_kimi_home", _PRINT_KIMI_HOME))})
            out, err, rc = self._run("pinless", task="hi", config=cfg)
            result = self._assert_result(out, err, rc, "completed", 0)
        finally:
            if old is None:
                os.environ.pop("BVH_PATH_SKILLS", None)
            else:
                os.environ["BVH_PATH_SKILLS"] = old
        with open(os.path.join(result["child_home"], "home-seed.json"),
                  encoding="utf-8") as f:
            record = json.load(f)
        self.assertIsNone(record["skills_pinned"])
        self.assertEqual(record["skills_pin_note"], "source_unavailable")
        self.assertFalse(os.path.isdir(os.path.join(result["child_home"], "skills")))


class TestSkillPins(unittest.TestCase):
    """RUN-4: the child home is seeded with the role's pinned skills."""

    def setUp(self):
        import hashlib
        import tempfile
        self.mod = load_delegate_module()
        self.tmp = tempfile.mkdtemp(prefix="delegate-pins-")
        self.source = os.path.join(self.tmp, "source")
        os.makedirs(os.path.join(self.source, "test-driven-development"))
        body = "---\nname: test-driven-development\n---\n# tdd\n"
        with open(os.path.join(self.source, "test-driven-development", "SKILL.md"),
                  "w", encoding="utf-8") as f:
            f.write(body)
        # The pin's hash is of the bytes on disk (a text write is CRLF on
        # Windows), so read the fixture back rather than hashing the string.
        skill_dir = Path(os.path.join(self.source, "test-driven-development"))
        self.hash = hashlib.sha256((skill_dir / "SKILL.md").read_bytes()).hexdigest()
        tree = hashlib.sha256()
        for rel, digest in sorted(
                (str(path.relative_to(skill_dir)).replace(os.sep, "/"),
                 hashlib.sha256(path.read_bytes()).hexdigest())
                for path in skill_dir.rglob("*") if path.is_file()):
            tree.update(rel.encode("utf-8"))
            tree.update(bytes([0]))
            tree.update(digest.encode("utf-8"))
            tree.update(bytes([10]))
        self.tree = tree.hexdigest()
        self.pins = {"roles": {"worker": ["test-driven-development"]},
                     "skills": {"test-driven-development": {
                         "sha256": self.hash, "tree_sha256": self.tree}}}
        # A child home is a write path inside the dispatch scratch class.
        self.scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(self.scratch)
        self._old_scratch = os.environ.get("MODEL_PROCTOR_SCRATCH")
        os.environ["MODEL_PROCTOR_SCRATCH"] = self.scratch

    def tearDown(self):
        if self._old_scratch is None:
            os.environ.pop("MODEL_PROCTOR_SCRATCH", None)
        else:
            os.environ["MODEL_PROCTOR_SCRATCH"] = self._old_scratch
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_child_home_is_seeded_with_the_worker_pins(self):
        home = os.path.join(self.scratch, "child")
        os.makedirs(home)
        self.mod.create_isolated_home(home, pins=self.pins,
                                      pins_source=self.source)
        skill = os.path.join(home, "skills", "test-driven-development", "SKILL.md")
        self.assertTrue(os.path.isfile(skill))
        with open(os.path.join(home, "skills.pins.json"), encoding="utf-8") as f:
            record = json.load(f)
        self.assertEqual(record["role"], "worker")
        self.assertEqual(record["hashes"]["test-driven-development"]["sha256"],
                         self.hash)
        self.assertEqual(
            record["hashes"]["test-driven-development"]["tree_sha256"], self.tree)

    def test_a_drifted_source_stops_the_home(self):
        home = os.path.join(self.scratch, "child2")
        os.makedirs(home)
        bad = {"roles": {"worker": ["test-driven-development"]},
               "skills": {"test-driven-development": {
                   "sha256": "0" * 64, "tree_sha256": "0" * 64}}}
        with self.assertRaises(Exception) as ctx:
            self.mod.create_isolated_home(home, pins=bad, pins_source=self.source)
        self.assertIn("pin_mismatch", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(home, "skills")))

    def test_the_source_is_derived_from_the_skills_root(self):
        root = os.path.join(self.tmp, "kimi", "skills")
        os.makedirs(root)
        old = os.environ.get("BVH_PATH_SKILLS")
        os.environ["BVH_PATH_SKILLS"] = root
        try:
            source = self.mod.skill_pins_source()
        finally:
            if old is None:
                os.environ.pop("BVH_PATH_SKILLS", None)
            else:
                os.environ["BVH_PATH_SKILLS"] = old
        self.assertEqual(os.path.normcase(source),
                         os.path.normcase(os.path.join(
                             self.tmp, "kimi", "plugins", "managed",
                             "superpowers", "skills")))


if __name__ == "__main__":
    unittest.main()
