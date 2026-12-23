#!/usr/bin/env python3
"""agents.allow_breakaway — validator, job-flag composition, and behaviour.

The flag shipped in b93bb4b with no test of any kind: not the validator
branch, not the flag composition, not the end-to-end path. It changes process
containment, which is the delegate's core safety property, so it gets one.

Windows-only mechanics are skipped elsewhere; the validator test is portable.

Run: python -m unittest discover -s delegate/tests -v
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

_DELEGATE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_DELEGATE_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_RUNNER_DIR = Path(__file__).resolve().parents[2] / "runner"
if str(_RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNNER_DIR))

import delegate  # noqa: E402
from test_delegate import (  # noqa: E402
    DelegateTestBase, make_agent, try_read_pid, _ECHO_ARG, _EXIT_CODE,
    _PID_SLEEPER,
)

_IS_WINDOWS = sys.platform == "win32"


class TestBreakawayValidation(DelegateTestBase):
    """The validator must enforce bool, like every other typed agent key."""

    def _agent_with(self, value):
        a = make_agent(self.echo_script)
        a["allow_breakaway"] = value
        return self._config({"test-agent": a})

    def test_non_bool_rejected(self):
        for bad in ("true", 1, [], {}, None):
            with self.subTest(value=bad):
                cfg = self._agent_with(bad)
                out, err, rc = self._run("test-agent", task="hello", config=cfg)
                self._assert_result(out, err, rc, "invalid", 64)

    @unittest.skipUnless(_IS_WINDOWS, "breakaway dispatch requires WMI (Windows-only)")
    def test_true_accepted(self):
        a = make_agent(self.echo_script)
        a["prompt_delivery"] = "argument"
        a["allow_breakaway"] = True
        cfg = self._config({"test-agent": a})
        # timeout_wrap 240: a cold-runner WMI spawn can retry up to
        # _WMI_SPAWN_ATTEMPTS times before failing loud (worst case ~170s).
        out, err, rc = self._run("test-agent", task="hello", config=cfg,
                                 timeout_wrap=240)
        self._assert_result(out, err, rc, "completed", 0)

    def test_false_accepted(self):
        cfg = self._agent_with(False)
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)

    def test_absent_defaults_to_false(self):
        """Omitting the key must keep the legacy containment guarantee."""
        cfg = self._config({"test-agent": make_agent(self.echo_script)})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)

    def test_stdin_delivery_rejected_with_breakaway(self):
        """WMI launch cannot pipe stdin; a breakaway+stdin config must be
        refused at load, not discovered as a hung child at dispatch."""
        a = make_agent(self.echo_script)  # prompt_delivery="stdin"
        a["allow_breakaway"] = True
        cfg = self._config({"test-agent": a})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = self._assert_result(out, err, rc, "invalid", 64)
        self.assertIn("prompt_delivery", result["error"])


class TestOnTimeoutValidation(DelegateTestBase):
    """TOOL-033: on_timeout is typed, valued, and coupled to breakaway."""

    def _agent_with(self, on_timeout, allow_breakaway):
        # prompt_delivery="argument": WMI-detached launch (TOOL-032) cannot
        # pipe stdin, so breakaway+stdin is refused for a different reason —
        # keep this helper exercising the on_timeout rules only.
        a = make_agent(self.echo_script, prompt_delivery="argument")
        a["on_timeout"] = on_timeout
        a["allow_breakaway"] = allow_breakaway
        return self._config({"test-agent": a})

    def test_bad_value_rejected(self):
        for bad in ("detach", True, 1, None, ""):
            with self.subTest(value=bad):
                cfg = self._agent_with(bad, True)
                out, err, rc = self._run("test-agent", task="hello", config=cfg)
                self._assert_result(out, err, rc, "invalid", 64)

    def test_report_detached_requires_breakaway(self):
        cfg = self._agent_with("report_detached", False)
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "invalid", 64)

    @unittest.skipUnless(_IS_WINDOWS, "breakaway dispatch requires WMI (Windows-only)")
    def test_report_detached_with_breakaway_accepted(self):
        cfg = self._agent_with("report_detached", True)
        out, err, rc = self._run("test-agent", task="hello", config=cfg,
                                 timeout_wrap=240)
        self._assert_result(out, err, rc, "completed", 0)

    def test_absent_defaults_to_kill_tree(self):
        cfg = self._config({"test-agent": make_agent(self.echo_script)})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        self._assert_result(out, err, rc, "completed", 0)


class TestOnTimeoutTemplateGuard(DelegateTestBase):
    """Model-mode dispatch always owns its payload's lifetime."""

    def _template(self):
        # Model-mode templates are argument-delivered (agents.example.json);
        # stdin would trip the TOOL-032 breakaway/stdin rule instead of the
        # on_timeout guards under test.
        tpl = make_agent(self.echo_script, prompt_delivery="argument")
        tpl["command"] = [sys.executable, "-m", "{model}", "-p"]
        return tpl

    def test_template_report_detached_rejected(self):
        tpl = self._template()
        tpl["allow_breakaway"] = True   # reach the template guard, not the
        tpl["on_timeout"] = "report_detached"  # agent-level coupling refusal
        cfg = self._config({"test-agent": make_agent(self.echo_script)},
                           extra={"model_dispatch_template": tpl})
        out, err, rc = self._run("test-agent", task="hello", config=cfg)
        result = self._assert_result(out, err, rc, "invalid", 64)
        self.assertIn("on_timeout", result["error"])

    def test_resolve_model_agent_forces_kill_tree(self):
        tpl = self._template()
        tpl["allow_breakaway"] = False
        agent = delegate.resolve_model_agent(
            {"model_dispatch_template": tpl}, "vendor/model-x", write=False)
        self.assertEqual(agent["on_timeout"], "kill_tree")
        self.assertFalse(agent["allow_breakaway"])


@unittest.skipUnless(_IS_WINDOWS, "Job Objects are Windows-only")
class TestBreakawayJobFlags(unittest.TestCase):
    """create_kill_on_close_job composes LimitFlags correctly.

    Queried back from the kernel rather than asserted on the input struct, so
    the test fails if SetInformationJobObject silently rejects the flags.
    """

    def _limit_flags(self, allow_breakaway):
        import ctypes
        job = delegate.create_kill_on_close_job(allow_breakaway)
        try:
            info = delegate._JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            returned = ctypes.c_uint32(0)
            ok = delegate._k32.QueryInformationJobObject(
                job, delegate._JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(returned))
            self.assertTrue(ok, "QueryInformationJobObject failed")
            return info.BasicLimitInformation.LimitFlags
        finally:
            delegate.close_job(job)

    def test_default_is_kill_on_close_only(self):
        flags = self._limit_flags(False)
        self.assertTrue(flags & delegate._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        self.assertFalse(
            flags & delegate._JOB_OBJECT_LIMIT_BREAKAWAY_OK,
            "default path must not permit breakaway — the legacy guarantee is "
            "that everything dies with the worker")

    def test_opt_in_adds_breakaway_without_dropping_kill_on_close(self):
        flags = self._limit_flags(True)
        self.assertTrue(
            flags & delegate._JOB_OBJECT_LIMIT_BREAKAWAY_OK,
            "allow_breakaway=True must set JOB_OBJECT_LIMIT_BREAKAWAY_OK")
        self.assertTrue(
            flags & delegate._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            "breakaway must not clear kill-on-close for non-escaping children")

    def test_flag_constant_value(self):
        """0x0400 is JOB_OBJECT_LIMIT_BREAKAWAY_OK per the Win32 headers."""
        self.assertEqual(delegate._JOB_OBJECT_LIMIT_BREAKAWAY_OK, 0x0400)
        self.assertEqual(delegate._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, 0x2000)


@unittest.skipUnless(_IS_WINDOWS, "WMI launch is Windows-only")
class TestWmiSpawn(unittest.TestCase):
    """wmi_spawn_detached: real Win32_Process.Create round-trips, read back
    from the kernel (pid + exit code), not from the PowerShell stdout alone."""

    def test_spawn_returns_live_pid_and_exit_code(self):
        pid = delegate.wmi_spawn_detached("cmd.exe /c exit 0", tempfile.gettempdir())
        self.assertIsInstance(pid, int)
        self.assertGreater(pid, 0)
        handle = delegate.open_waitable_process(pid)
        try:
            rc = None
            deadline = time.time() + 30
            while rc is None and time.time() < deadline:
                rc = delegate.reap_handle(handle, 500)
            self.assertEqual(rc, 0, "cmd /c exit 0 must reap with exit code 0")
        finally:
            delegate.close_process_handle(handle)

    def test_bad_command_raises_custody_error(self):
        # Win32_Process.Create returns nonzero ReturnValue for a missing exe;
        # the helper must raise, never return a bogus pid or fall back.
        # The 5 s cold-start backoff is a production allowance, not this rule:
        # the refusal is what is under test, so the retries run without it.
        with unittest.mock.patch.object(delegate, "_WMI_SPAWN_RETRY_BACKOFF_S", 0.0):
            with self.assertRaises(delegate.CustodyError):
                delegate.wmi_spawn_detached(
                    r"C:\no\such\exe-mp103-zzz.exe /c exit 0", tempfile.gettempdir())

    def test_bad_powershell_raises_custody_error(self):
        with unittest.mock.patch.object(
                delegate, "_POWERSHELL_EXE", r"C:\no\such\powershell-zzz.exe"), \
                unittest.mock.patch.object(delegate, "_WMI_SPAWN_RETRY_BACKOFF_S", 0.0):
            with self.assertRaises(delegate.CustodyError):
                delegate.wmi_spawn_detached("cmd.exe /c exit 0", tempfile.gettempdir())


class FakeClock:
    """A monotonic clock that only moves when the test says so."""

    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeRun:
    """Stands in for subprocess.run: records the timeouts, then behaves."""

    def __init__(self, clock, behave, cost=0.0):
        self.clock = clock
        self.behave = behave
        self.cost = cost
        self.timeouts = []

    def __call__(self, argv, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        self.clock.advance(self.cost)

        class Done:
            stdout = ""
            stderr = ""
        return self.behave()


class TestLaunchBudget(unittest.TestCase):
    """One wall budget for the whole detached launch (S-FAST round 3).

    The call and the clock are patched in (`delegate.subprocess.run`,
    `delegate.time`), the way the rest of the suite does it: nothing waits.
    """

    def setUp(self):
        self.clock = FakeClock()
        for target, attribute, value in (
                (delegate, "_IS_WINDOWS", True),
                (delegate.time, "monotonic", self.clock),
                (delegate.time, "sleep", self.clock.advance)):
            patcher = unittest.mock.patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def spawn(self, runner, deadline=None):
        with unittest.mock.patch.object(delegate.subprocess, "run", runner):
            return delegate.wmi_spawn_detached("cmd.exe /c exit 0", ".",
                                               deadline=deadline)

    def failing(self, cost):
        return FakeRun(self.clock, lambda: (_ for _ in ()).throw(
            OSError("launcher missing")), cost=cost)

    def test_the_budget_covers_every_attempt(self):
        runner = self.failing(40.0)
        with self.assertRaises(delegate.CustodyError) as caught:
            self.spawn(runner)
        # 40 s a call: the third call starts at 90 s with 10 s left, and the
        # budget stops a fourth
        self.assertEqual(len(runner.timeouts), 3)
        message = str(caught.exception)
        self.assertIn("budget of 100s", message)
        self.assertIn("3 attempt(s)", message)

    def test_a_call_gets_what_is_left_of_the_budget(self):
        runner = self.failing(60.0)
        with self.assertRaises(delegate.CustodyError):
            self.spawn(runner)
        self.assertAlmostEqual(runner.timeouts[0], 100.0, places=1)
        # 60 s + the 5 s backoff: 35 s left, and the call gets all of it
        self.assertAlmostEqual(runner.timeouts[1], 35.0, places=1)

    def test_no_attempt_starts_with_less_than_five_seconds_left(self):
        runner = FakeRun(self.clock, lambda: None)
        self.clock.advance(delegate._WMI_TOTAL_BUDGET_S - 3.0)   # 3 s left
        with self.assertRaises(delegate.CustodyError) as caught:
            self.spawn(runner, deadline=delegate._WMI_TOTAL_BUDGET_S)
        self.assertEqual(runner.timeouts, [])
        self.assertIn("budget of 100s", str(caught.exception))

    def test_a_timed_out_call_is_never_retried(self):
        runner = FakeRun(self.clock, lambda: (_ for _ in ()).throw(
            subprocess.TimeoutExpired("powershell", 100)), cost=100.0)
        with self.assertRaises(delegate.CustodyError) as caught:
            self.spawn(runner)
        self.assertEqual(len(runner.timeouts), 1,
                         "a second call could create a second payload")
        message = str(caught.exception)
        self.assertIn("may have been created", message)
        self.assertIn("not retried", message)

    def test_a_successful_call_returns_the_pid(self):
        class Done:
            stdout = json.dumps({"ProcessId": 4242, "ReturnValue": 0})
            stderr = ""
        self.assertEqual(self.spawn(FakeRun(self.clock, lambda: Done())), 4242)

    def test_the_custody_retries_share_the_one_budget(self):
        calls = []
        deadlines = []

        def spawn(command_line, workspace, deadline=None):
            calls.append(1)
            deadlines.append(deadline)
            self.clock.advance(40.0)
            error = delegate.CustodyError("process already gone")
            error.winerror = 87
            raise error

        with unittest.mock.patch.object(delegate, "wmi_spawn_detached", spawn):
            with self.assertRaises(delegate.CustodyError) as caught:
                delegate._spawn_detached_payload(
                    "spec.json", ".", delegate._WMI_TOTAL_BUDGET_S)
        self.assertEqual(len(calls), delegate._DETACH_CUSTODY_ATTEMPTS)
        self.assertEqual(deadlines, [delegate._WMI_TOTAL_BUDGET_S] * len(calls),
                         "every custody retry is handed the one deadline")
        self.assertIn("budget of 100s", str(caught.exception))

    def test_the_budget_ends_before_the_runner_wrapper_does(self):
        """The budget's message must appear before the wrapper's deadline."""
        import runner as runner_module      # the wrapper's own number
        margin = runner_module._timeout_stack().RUNNER_BREAKER_MARGIN_S
        self.assertLessEqual(delegate._WMI_TOTAL_BUDGET_S + 15, margin,
                             "the launch budget must leave the wrapper's "
                             "deadline room to report the budget")


class TestWmiSpawnRetry(unittest.TestCase):
    """Cold-start resilience for wmi_spawn_detached.

    CI run 36264707350 (PR #112): test_true_accepted — the delegate suite's
    FIRST real Win32_Process.Create — returned internal_error on a freshly
    booted windows-latest runner while every later WMI spawn in the same job
    passed. A cold host races Winmgmt/PowerShell startup, so a launcher-level
    failure (invocation error, launch timeout, unparseable output) is
    transient and must be retried a bounded number of times before the
    fail-loud CustodyError. A nonzero ReturnValue is WMI's definitive answer
    (bad command line) — retrying cannot change it and would only delay the
    fail-loud contract.
    """

    def _completed(self, pid=1234, rv=0):
        return subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout=json.dumps({"ProcessId": pid, "ReturnValue": rv}),
            stderr="")

    def _spawn(self, fake_run):
        with unittest.mock.patch.object(delegate, "_IS_WINDOWS", True), \
                unittest.mock.patch.object(delegate.subprocess, "run", fake_run), \
                unittest.mock.patch.object(delegate.time, "sleep"):
            return delegate.wmi_spawn_detached(
                "cmd.exe /c exit 0", tempfile.gettempdir())

    def test_transient_invocation_failure_is_retried(self):
        """An invocation error is transient: retried inside the budget.

        (A *timeout* is not: it may have created its payload, and the launch
        budget tests hold that rule — TestLaunchBudget.)
        """
        calls = []

        def fake_run(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("cold start: the launcher could not be started")
            return self._completed()

        self.assertEqual(self._spawn(fake_run), 1234)
        self.assertEqual(len(calls), 2,
                         "a cold-start launcher failure must be retried")

    def test_unparseable_output_retried_then_raises(self):
        garbage = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="boom", stderr="")
        with unittest.mock.patch.object(
                delegate, "_IS_WINDOWS", True), \
                unittest.mock.patch.object(
                    delegate.subprocess, "run", return_value=garbage) as m, \
                unittest.mock.patch.object(delegate.time, "sleep"):
            with self.assertRaises(delegate.CustodyError):
                delegate.wmi_spawn_detached(
                    "cmd.exe /c exit 0", tempfile.gettempdir())
        self.assertEqual(m.call_count, delegate._WMI_SPAWN_ATTEMPTS,
                         "persistent launcher failure stays fail-loud after "
                         "the bounded retries")

    def test_definitive_return_value_not_retried(self):
        with unittest.mock.patch.object(
                delegate, "_IS_WINDOWS", True), \
                unittest.mock.patch.object(
                    delegate.subprocess, "run",
                    return_value=self._completed(rv=8)) as m, \
                unittest.mock.patch.object(delegate.time, "sleep"):
            with self.assertRaises(delegate.CustodyError):
                delegate.wmi_spawn_detached(
                    r"C:\no\such\exe-zzz.exe", tempfile.gettempdir())
        self.assertEqual(m.call_count, 1,
                         "a nonzero ReturnValue is WMI's definitive answer; "
                         "retrying only delays the fail-loud contract")


class TestDetachCustodyRetry(DelegateTestBase):
    """PR #112 CI run 36267769104: on a cold windows-latest runner the job's
    FIRST WMI-spawned bootstrap died before OpenProcess could take a handle
    (winerror 87, invalid parameter = no such process), while every later
    detached dispatch in the same job succeeded. A spawn whose process no
    longer exists at custody establishment launched nothing that still runs,
    so respawning abandons no payload — retry it. A live-but-unopenable
    process (access denied) is the opposite: a second spawn would strand the
    first payload outside every custody, so it must fail loud immediately.
    """

    def _gone(self, winerror=87):
        e = delegate.CustodyError(
            f"OpenProcess(2480) failed: [WinError {winerror}]")
        e.winerror = winerror
        return e

    def _dispatch(self, open_side_effect):
        run_dir, acl_warning = delegate.create_run_dir()
        try:
            with unittest.mock.patch.object(
                    delegate, "wmi_spawn_detached", return_value=4321) as spawn, \
                    unittest.mock.patch.object(
                        delegate, "open_waitable_process",
                        side_effect=open_side_effect), \
                    unittest.mock.patch.object(
                        delegate, "reap_handle", return_value=0), \
                    unittest.mock.patch.object(delegate, "close_process_handle"), \
                    unittest.mock.patch.object(
                        delegate.killauthority, "KillAuthority"), \
                    unittest.mock.patch.object(delegate.time, "sleep"):
                result, code = delegate._run_detached_dispatch(
                    "test-agent",
                    make_agent(self.echo_script, prompt_delivery="argument"),
                    {"default_kill_grace_seconds": 2,
                     "max_stdout_bytes": 65536, "max_stderr_bytes": 65536},
                    [sys.executable, self.echo_script, "hello"],
                    self.workspace, {"PATH": os.environ.get("PATH", "")},
                    None, run_dir, acl_warning, 30, time.monotonic())
            return result, code, spawn
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)

    def test_spawn_gone_at_open_is_retried(self):
        result, code, spawn = self._dispatch([self._gone(), 999])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(code, delegate.EXIT_OK)
        self.assertEqual(spawn.call_count, 2,
                         "a bootstrap gone at OpenProcess must be respawned")

    def test_spawn_gone_retries_exhausted_fails_loud(self):
        result, code, spawn = self._dispatch(
            [self._gone()] * (delegate._DETACH_CUSTODY_ATTEMPTS + 1))
        self.assertEqual(result["status"], "internal_error")
        self.assertEqual(code, delegate.EXIT_INTERNAL)
        self.assertEqual(spawn.call_count, delegate._DETACH_CUSTODY_ATTEMPTS)

    def test_live_but_unopenable_process_is_never_retried(self):
        result, code, spawn = self._dispatch([self._gone(5)])
        self.assertEqual(result["status"], "internal_error")
        self.assertEqual(spawn.call_count, 1,
                         "access denied means the process is LIVE; a second "
                         "spawn would abandon it outside every custody")

    @unittest.skipUnless(_IS_WINDOWS, "OpenProcess is Windows-only")
    def test_open_waitable_process_error_carries_winerror(self):
        with unittest.mock.patch.object(
                delegate._k32, "OpenProcess", return_value=None), \
                unittest.mock.patch.object(
                    delegate.ctypes, "get_last_error", return_value=87):
            with self.assertRaises(delegate.CustodyError) as ctx:
                delegate.open_waitable_process(999999)
        self.assertEqual(ctx.exception.winerror, 87)


class TestDetachedFailLoud(DelegateTestBase):
    """Fail-loud contract: when detached custody cannot be established the
    dispatch is internal_error and NOTHING is launched — never a silent
    fallback into the kill-on-close job (#103)."""

    def test_wmi_failure_is_internal_error_and_launches_nothing(self):
        agent = make_agent(self.echo_script, prompt_delivery="argument")
        agent["allow_breakaway"] = True
        run_dir, acl_warning = delegate.create_run_dir()
        try:
            with unittest.mock.patch.object(
                    delegate, "wmi_spawn_detached",
                    side_effect=delegate.CustodyError("simulated wmi outage")):
                result, exit_code = delegate._run_detached_dispatch(
                    "test-agent", agent,
                    {"default_kill_grace_seconds": 2,
                     "max_stdout_bytes": 65536,
                     "max_stderr_bytes": 65536},
                    [sys.executable, self.echo_script, "hello"],
                    self.workspace, {"PATH": os.environ.get("PATH", "")},
                    None, run_dir, acl_warning, 30, time.monotonic())
            self.assertEqual(result["status"], "internal_error")
            self.assertEqual(exit_code, delegate.EXIT_INTERNAL)
            self.assertIn("simulated wmi outage", result["error"])
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)


@unittest.skipUnless(_IS_WINDOWS, "detached dispatch requires WMI (Windows-only)")
class TestDetachedDispatch(DelegateTestBase):
    """End-to-end detached dispatch through real delegate.py subprocesses."""

    def _detached_config(self, script, **kw):
        a = make_agent(script, prompt_delivery="argument", **kw)
        a["allow_breakaway"] = True
        return self._config({"test-agent": a})

    def test_completed_echo_roundtrip(self):
        script = self._script("echo_arg", _ECHO_ARG)
        cfg = self._detached_config(script)
        out, err, rc = self._run("test-agent", task="hello", config=cfg,
                                 timeout_wrap=240)
        result = self._assert_result(out, err, rc, "completed", 0)
        self.assertEqual(result["stdout"], "hello")
        self.assertEqual(result["child_exit_code"], 0)

    def test_exit_code_propagates_through_bootstrap(self):
        script = self._script("exit3", _EXIT_CODE)
        cfg = self._detached_config(script, extra_args=["3"])
        out, err, rc = self._run("test-agent", task="hello", config=cfg,
                                 timeout_wrap=240)
        result = self._assert_result(out, err, rc, "failed", 0)
        self.assertEqual(result["child_exit_code"], 3)

    def test_timeout_kills_detached_payload(self):
        """Detachment changes WHO owns the payload when the LAUNCHER dies;
        the delegate's own timeout kill must still work while it lives."""
        pid_file = os.path.join(self.tmpdir, "timeout-pid.txt")
        script = self._script("sleeper-to", _PID_SLEEPER)
        a = make_agent(script, prompt_delivery="argument")
        a["allow_breakaway"] = True
        a["default_timeout"] = 5
        a["minimum_timeout"] = 5
        cfg = self._config({"test-agent": a})
        out, err, rc = self._run("test-agent", task=pid_file, timeout=5,
                                 config=cfg, timeout_wrap=180)
        self._assert_result(out, err, rc, "timeout", 124)
        with open(pid_file) as f:
            payload_pid = int(f.read().strip())
        deadline = time.time() + 30
        while delegate.is_pid_alive(payload_pid) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(delegate.is_pid_alive(payload_pid),
                         "timeout kill must still reach a detached payload's tree")


@unittest.skipUnless(_IS_WINDOWS, "detached budget semantics need WMI (Windows-only)")
class TestReportDetached(DelegateTestBase):
    """TOOL-033: budget expiry on a detached payload is reported, never killed.

    Ruling (plan-vs-code reconciliation): since TOOL-032 every breakaway
    agent launches via WMI (_run_detached_dispatch), so the payload is never
    inside a Job Object — there is no job close to reap a "direct child".
    "Never kill" therefore means the payload is ALIVE after the delegate
    exits; the test pins survival and reaps the payload itself for hygiene.
    child_pid is the delegate-known bootstrap pid — informational only
    (Windows recycles pids; nothing may kill by it later).
    """

    def _sleeper_config(self, script_name, pid_name, on_timeout):
        sleeper = self._script(script_name, _PID_SLEEPER)
        pid_file = os.path.join(self.workspace, pid_name)
        a = make_agent(sleeper, prompt_delivery="argument",
                       extra_args=[pid_file],
                       default_timeout=3, minimum_timeout=1,
                       maximum_timeout=300)
        a["allow_breakaway"] = True
        if on_timeout is not None:
            a["on_timeout"] = on_timeout
        return self._config({"test-agent": a}), pid_file

    def _reap_payload(self, pid_file):
        if os.path.exists(pid_file):
            with open(pid_file) as f:
                pid = int(f.read().strip())
            subprocess.run([delegate._TASKKILL_EXE, "/PID", str(pid),
                            "/T", "/F"],
                           capture_output=True, timeout=15,
                           env=delegate._MINIMAL_TOOL_ENV)

    def test_budget_expiry_reports_detached_never_kills(self):
        cfg, pid_file = self._sleeper_config("det_sleeper", "det_pid.txt",
                                             "report_detached")
        t0 = time.monotonic()
        out, err, rc = self._run("test-agent", task="ignored", config=cfg,
                                 timeout_wrap=180)
        wall = time.monotonic() - t0
        result = self._assert_result(out, err, rc,
                                     "payload_running_detached", 125)
        try:
            self.assertIsNone(result["child_exit_code"])
            # No kill sequence ran (grace + taskkills would add seconds);
            # the wall bound is smoke only — WMI cold start dominates. The
            # load-bearing pins are status/attribution/survival below.
            self.assertLess(wall, 60)
            self.assertIsInstance(result["child_pid"], int)
            self.assertEqual(result["kill_authority"], "none")
            self.assertIn("reported, not killed", result["error"])
            with open(pid_file) as f:
                payload_pid = int(f.read().strip())
            # The escaped payload is OUTSIDE every job (TOOL-032), so
            # "reported, never killed" means it is still running after the
            # delegate exited. Survival here is the fix, not a leak.
            self.assertTrue(delegate.is_pid_alive(payload_pid),
                            "detached payload died at budget expiry — the "
                            "report path must never kill")
        finally:
            self._reap_payload(pid_file)

    def test_kill_tree_remains_the_default_with_breakaway(self):
        # allow_breakaway alone must NOT change timeout behavior — the
        # on_timeout opt-in is a separate, deliberate config act.
        cfg, pid_file = self._sleeper_config("kill_sleeper", "kill_pid.txt",
                                             None)
        out, err, rc = self._run("test-agent", task="ignored", config=cfg,
                                 timeout_wrap=180)
        result = self._assert_result(out, err, rc, "timeout", 124)
        self.assertIsNone(result["child_pid"])
        self.assertEqual(result["kill_authority"], "delegate:timeout")


@unittest.skipUnless(_IS_WINDOWS, "detached custody is Windows-only")
class TestDetachedCustodyRegression(DelegateTestBase):
    """#103 regression signature: the delegate's launcher dies to an
    EXTERNAL kill (this test kills it directly, standing in for any outside
    terminator — pre-TOOL-036 that was the runner's proc.kill; the runner
    has been read-only since), the delegate's job handle closes, and
    KILL_ON_JOB_CLOSE wipes the worker tree. A detached payload must not be
    in that job at all. The paired control proves the cascade still fires
    for contained workers, so the survival assertion is load-bearing."""

    def _popen_delegate(self, agent, config, task):
        argv = [sys.executable, str(_DELEGATE_DIR / "delegate.py"),
                "--agent", agent, "--workspace", self.workspace,
                "--task", task, "--timeout", "60"]
        env = dict(os.environ)
        env["DELEGATE_CONFIG"] = config
        return subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env)

    def _launch_then_kill_launcher(self, allow_breakaway):
        tag = "detached" if allow_breakaway else "contained"
        pid_file = os.path.join(self.tmpdir, f"pid-{tag}.txt")
        script = self._script(f"sleeper-{tag}", _PID_SLEEPER)
        a = make_agent(script, prompt_delivery="argument")
        a["allow_breakaway"] = allow_breakaway
        a["default_timeout"] = 300
        a["minimum_timeout"] = 5
        a["maximum_timeout"] = 300
        cfg = self._config({"test-agent": a})
        proc = self._popen_delegate("test-agent", cfg, pid_file)
        try:
            # the launch budget is 150 s (delegate._WMI_TOTAL_BUDGET_S), so
            # this window is only a ceiling above it: a healthy launch ends
            # it in seconds, and a launcher that ended with an error ends it
            # at once (the proc.poll() branch below).
            deadline = time.time() + 180
            payload_pid = None
            while payload_pid is None:
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    self.fail(f"delegate exited early rc={proc.returncode}: "
                              f"{out.decode('utf-8', 'replace')!r} "
                              f"{err.decode('utf-8', 'replace')!r}")
                payload_pid = try_read_pid(pid_file)
                self.assertLess(time.time(), deadline,
                                f"{tag} payload never wrote its pid file")
                if payload_pid is None:
                    time.sleep(0.05)
            proc.kill()  # exactly what runner.run_delegate does on wrapper timeout
            proc.wait(timeout=30)
            return payload_pid
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)

    def _kill_payload(self, pid):
        subprocess.run([delegate._TASKKILL_EXE, "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=15,
                       env=delegate._MINIMAL_TOOL_ENV)

    def test_detached_payload_survives_launcher_death(self):
        payload_pid = self._launch_then_kill_launcher(allow_breakaway=True)
        try:
            time.sleep(2)  # let any job-close cascade land before asserting
            self.assertTrue(
                delegate.is_pid_alive(payload_pid),
                "detached payload died with its launcher — #103 regression")
        finally:
            self._kill_payload(payload_pid)

    def test_contained_payload_dies_with_launcher(self):
        """Control: without allow_breakaway the job-close cascade must still
        kill the worker — otherwise the survival test above proves nothing."""
        payload_pid = self._launch_then_kill_launcher(allow_breakaway=False)
        try:
            deadline = time.time() + 15
            while delegate.is_pid_alive(payload_pid) and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(
                delegate.is_pid_alive(payload_pid),
                "contained payload survived launcher death — the "
                "kill-on-close guarantee is broken")
        finally:
            self._kill_payload(payload_pid)


if __name__ == "__main__":
    unittest.main()
