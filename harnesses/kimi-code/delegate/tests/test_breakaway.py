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
        # _WMI_SPAWN_ATTEMPTS times before failing loud, inside the launch's
        # own 100 s budget (delegate._WMI_TOTAL_BUDGET_S).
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

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wmi-spawn-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.claims = os.path.join(self.tmpdir, "claim")

    def test_spawn_returns_live_pid_and_exit_code(self):
        pid, handle, ended = delegate.wmi_spawn_detached(
            "cmd.exe /c exit 0", tempfile.gettempdir(), self.claims)
        self.assertIsInstance(pid, int)
        self.assertGreater(pid, 0)
        self.assertTrue(ended.endswith(".rc"), "the report path, per claim")
        self.assertFalse(os.path.exists(ended), "not written while it runs")
        try:
            rc = None
            deadline = time.time() + 30
            while rc is None and time.time() < deadline:
                rc = delegate.reap_handle(handle, 500)
            self.assertEqual(rc, 0, "cmd /c exit 0 must reap with exit code 0")
        finally:
            delegate.close_process_handle(handle)

    def test_bad_command_raises_custody_error(self):
        # Win32_Process.Create answers a missing exe with
        # {"ReturnValue": 9, "ProcessId": null}: the code is read first, so it
        # is WMI's definitive answer — raised at once, never retried.
        real = delegate._one_wmi_call
        calls = []

        def counted(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)

        with unittest.mock.patch.object(delegate, "_one_wmi_call", counted):
            with self.assertRaises(delegate.CustodyError) as caught:
                delegate.wmi_spawn_detached(
                    r"C:\no\such\exe-mp103-zzz.exe /c exit 0",
                    tempfile.gettempdir(), self.claims)
        self.assertEqual(len(calls), 1,
                         "a nonzero ReturnValue is final: exactly one call")
        self.assertIn("ReturnValue=9", str(caught.exception))

    def test_bad_powershell_raises_custody_error(self):
        with unittest.mock.patch.object(
                delegate, "_POWERSHELL_EXE", r"C:\no\such\powershell-zzz.exe"), \
                unittest.mock.patch.object(delegate, "_WMI_SPAWN_RETRY_BACKOFF_S", 0.0):
            with self.assertRaises(delegate.CustodyError):
                delegate.wmi_spawn_detached("cmd.exe /c exit 0",
                                            tempfile.gettempdir(), self.claims)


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
    """One budget and a claim per attempt (S-FAST rounds 4 and 5).

    The call and the clock are patched in (`delegate.subprocess.run`,
    `delegate.time`), the way the rest of the suite does it: nothing waits.
    Everything the test creates lives under one temp root.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="launch-budget-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.claims = os.path.join(self.tmpdir, "claim")
        self.clock = FakeClock()
        for target, attribute, value in (
                (delegate, "_IS_WINDOWS", True),
                (delegate.time, "monotonic", self.clock),
                (delegate.time, "sleep", self.clock.advance)):
            patcher = unittest.mock.patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def claim_path(self, attempt=1):
        return delegate._claim_file(self.claims, attempt)

    def child_claim(self, attempt=1, pid=4242):
        """What the bootstrap does FIRST: rename its claim into place."""
        with open(self.claim_path(attempt), "w", encoding="utf-8") as handle:
            handle.write(str(pid))

    def spawn(self, runner, deadline=None, claim_prefix=None):
        with unittest.mock.patch.object(delegate.subprocess, "run", runner):
            return delegate.wmi_spawn_detached(
                "cmd.exe /c exit 0", ".", claim_prefix or self.claims,
                deadline=deadline)

    def bootstrap_starts_a_payload(self, claim):
        """Run the REAL bootstrap on a claim; True if it started the payload."""
        run_dir = tempfile.mkdtemp(prefix="claim-real-", dir=self.tmpdir)
        counter = os.path.join(run_dir, "started.txt")
        spec_path = os.path.join(run_dir, "detach_spec.json")
        delegate.write_detach_spec(spec_path, {
            "argv": [sys.executable, "-c", _ONE_PAYLOAD, counter],
            "cwd": run_dir,
            "env": dict(_CHILD_ENV),
            "stdout_log": os.path.join(run_dir, "stdout.log"),
            "stderr_log": os.path.join(run_dir, "stderr.log"),
        })
        done = subprocess.run(
            [sys.executable, "-c", delegate._DETACH_BOOTSTRAP, spec_path, claim],
            capture_output=True, timeout=60, env=dict(_CHILD_ENV))
        self.assertEqual(done.returncode, 125,
                         "a taken claim is a lost claim: 125, no payload")
        return os.path.exists(counter)

    def failing(self, cost):
        return FakeRun(self.clock, lambda: (_ for _ in ()).throw(
            OSError("launcher missing")), cost=cost)

    def test_the_budget_covers_every_attempt(self):
        runner = self.failing(40.0)
        with self.assertRaises(delegate.CustodyError) as caught:
            self.spawn(runner)
        # 40 s a call, each without an answer and each claim won by the
        # launcher: the third call starts at 90 s with 10 s left
        self.assertEqual(len(runner.timeouts), 3)
        message = str(caught.exception)
        self.assertIn("budget of 100s", message)
        self.assertIn("3 attempt(s)", message)

    def test_the_attempts_message_is_its_own(self):
        """Attempts exhausted with budget left is not the budget's message."""
        runner = self.failing(0.0)
        with self.assertRaises(delegate.CustodyError) as caught:
            self.spawn(runner)
        message = str(caught.exception)
        self.assertIn("made all 5 attempt(s)", message)
        self.assertNotIn("budget of", message)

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

    def test_a_timeout_is_retried_when_the_launcher_wins_the_claim(self):
        """The child never started, so the retry cannot make a second one.

        The claim is TAKEN, not merely looked for: it has to exist before the
        next call, and the real bootstrap run on it starts nothing.
        """
        taken = []

        def timeout_after_taking_the_claim():
            taken.append([os.path.exists(self.claim_path(n)) for n in (1, 2)])
            raise subprocess.TimeoutExpired("powershell", 100)

        runner = FakeRun(self.clock, timeout_after_taking_the_claim, cost=10.0)
        with self.assertRaises(delegate.CustodyError):
            self.spawn(runner)
        self.assertEqual(len(runner.timeouts), delegate._WMI_SPAWN_ATTEMPTS,
                         "every attempt's claim was the launcher's, so each "
                         "timeout was retried (cost 10 s leaves the budget)")
        self.assertTrue(taken[1][0],
                        "call 2 ran only because the launcher had TAKEN claim 1")
        self.assertFalse(taken[1][1], "claim 2 belongs to the running call")
        self.assertFalse(self.bootstrap_starts_a_payload(self.claim_path(1)),
                         "a bootstrap that arrives late finds the claim taken "
                         "and starts nothing")

    def test_a_timeout_with_the_childs_claim_takes_that_child_into_custody(self):
        def child_owned_timeout():
            self.child_claim()
            raise subprocess.TimeoutExpired("powershell", 100)

        runner = FakeRun(self.clock, child_owned_timeout, cost=10.0)
        with unittest.mock.patch.object(delegate, "open_waitable_process",
                                        lambda pid: ("handle", pid)):
            pid, handle, ended = self.spawn(runner)
        self.assertEqual(pid, 4242, "the pid comes from the claim")
        self.assertTrue(ended.endswith(".rc"), "the report path, per claim")
        self.assertEqual(len(runner.timeouts), 1, "no second launch")

    def test_the_launch_hands_powershell_its_own_appdata(self):
        """A minimal env has no LOCALAPPDATA; PowerShell gets a scratch one."""
        appdata = tempfile.mkdtemp(prefix="mp-wmi-appdata-", dir=self.tmpdir)
        seen = []

        class Done:
            stdout = json.dumps({"ProcessId": 4242, "ReturnValue": 0})
            stderr = ""

        def look(argv, **kwargs):
            env = kwargs["env"]
            seen.append(env.get("LOCALAPPDATA"))
            seen.append(env.get("APPDATA"))
            seen.append(os.path.isdir(appdata))
            return Done()

        with unittest.mock.patch.object(delegate.tempfile, "mkdtemp",
                                        lambda **kw: appdata), \
                unittest.mock.patch.object(delegate, "open_waitable_process",
                                           lambda pid: ("handle", pid)):
            pid, handle, ended = self.spawn(look)
        self.assertEqual(pid, 4242)
        self.assertEqual(seen, [appdata, appdata, True],
                         "the PowerShell call must carry the scratch appdata, "
                         "and the folder must exist while it runs")

    def test_the_scratch_folder_is_gone_after_a_timeout(self):
        """PR #170's PowerShell scratch folder: dropped on a timeout too."""
        appdata = tempfile.mkdtemp(prefix="mp-wmi-appdata-")
        self.addCleanup(shutil.rmtree, appdata, ignore_errors=True)
        runner = FakeRun(self.clock, lambda: (_ for _ in ()).throw(
            subprocess.TimeoutExpired("powershell", 100)), cost=10.0)
        with unittest.mock.patch.object(delegate.tempfile, "mkdtemp",
                                        lambda **kw: appdata):
            with self.assertRaises(delegate.CustodyError):
                self.spawn(runner)
        self.assertFalse(os.path.exists(appdata),
                         "the PowerShell scratch folder must not outlive the "
                         "launch, a timed-out call included")

    def test_a_junk_line_after_a_valid_one_is_settled_by_the_claim(self):
        """A valid answer followed by junk is no answer: the claim decides."""
        def junk_after_a_valid_line():
            self.child_claim(pid=4343)

            class Junk:
                stdout = json.dumps({"ProcessId": 4242, "ReturnValue": 0}) + "\nboom"
                stderr = ""
            return Junk()

        runner = FakeRun(self.clock, junk_after_a_valid_line, cost=10.0)
        with unittest.mock.patch.object(delegate, "open_waitable_process",
                                        lambda pid: ("handle", pid)):
            pid, handle, ended = self.spawn(runner)
        self.assertEqual(pid, 4343, "the claim's pid, not the junk line's")
        self.assertEqual(len(runner.timeouts), 1, "no second launch")

    def test_a_zero_or_null_pid_with_the_claim_won_is_retried(self):
        """ReturnValue 0 says a process may exist: the claim decides.

        The launcher takes the claim, so that attempt can start nothing and
        the retry is safe — this is not a final answer.
        """
        for answer in ({"ProcessId": 0, "ReturnValue": 0},
                       {"ProcessId": None, "ReturnValue": 0},
                       {"ReturnValue": 0}):
            with self.subTest(answer=answer):
                prefix = os.path.join(
                    tempfile.mkdtemp(dir=self.tmpdir), "claim")

                class NoPid:
                    stdout = json.dumps(answer)
                    stderr = ""

                runner = FakeRun(self.clock, lambda: NoPid(), cost=10.0)
                with self.assertRaises(delegate.CustodyError):
                    self.spawn(runner, claim_prefix=prefix)
                self.assertEqual(
                    len(runner.timeouts), delegate._WMI_SPAWN_ATTEMPTS,
                    "no usable pid is an UNCLEAR answer: every attempt's "
                    "claim was the launcher's, so each one was retried")

    def test_a_zero_or_null_pid_adopts_the_child_whose_claim_holds_a_pid(self):
        """An unclear answer with the child's claim on disk: adopt that child."""
        for answer in ({"ProcessId": 0, "ReturnValue": 0},
                       {"ProcessId": None, "ReturnValue": 0},
                       {"ReturnValue": 0}):
            with self.subTest(answer=answer):
                prefix = os.path.join(
                    tempfile.mkdtemp(dir=self.tmpdir), "claim")

                class NoPid:
                    stdout = json.dumps(answer)
                    stderr = ""

                def child_claimed():
                    with open(delegate._claim_file(prefix, 1), "w",
                              encoding="utf-8") as handle:
                        handle.write("4242")
                    return NoPid()

                runner = FakeRun(self.clock, child_claimed, cost=10.0)
                with unittest.mock.patch.object(
                        delegate, "open_waitable_process",
                        lambda pid: ("handle", pid)):
                    pid, handle, ended = self.spawn(runner, claim_prefix=prefix)
                self.assertEqual(pid, 4242, "the child's pid, from its claim")
                self.assertEqual(len(runner.timeouts), 1,
                                 "one payload: the child that claimed it")

    def test_no_launch_after_an_interrupt(self):
        runner = FakeRun(self.clock, lambda: None)
        delegate._interrupted.set()
        self.addCleanup(delegate._interrupted.clear)
        with self.assertRaises(delegate.CustodyError) as caught:
            self.spawn(runner)
        self.assertEqual(runner.timeouts, [])
        self.assertIn("interrupted", str(caught.exception).lower())

    def test_a_ctrl_c_mid_call_is_settled_by_the_childs_claim(self):
        """Ctrl-C must not abandon a child that started, nor launch a second."""
        def child_owned_interrupt():
            self.child_claim(pid=4343)
            raise KeyboardInterrupt()

        runner = FakeRun(self.clock, child_owned_interrupt, cost=10.0)
        self.addCleanup(delegate._interrupted.clear)
        with unittest.mock.patch.object(delegate, "open_waitable_process",
                                        lambda pid: ("handle", pid)):
            pid, handle, ended = self.spawn(runner)
        self.assertEqual(pid, 4343, "the child is owned, not abandoned")
        self.assertEqual(len(runner.timeouts), 1, "no second launch")
        self.assertTrue(delegate._interrupted.is_set(),
                        "the dispatch's wait loop must see the interrupt")

    def test_a_ctrl_c_before_the_claim_launches_nothing(self):
        runner = FakeRun(self.clock, lambda: (_ for _ in ()).throw(
            KeyboardInterrupt()), cost=10.0)
        self.addCleanup(delegate._interrupted.clear)
        with self.assertRaises(delegate.LaunchInterrupted) as caught:
            self.spawn(runner)
        self.assertEqual(len(runner.timeouts), 1)
        self.assertIn("interrupted", str(caught.exception).lower())
        self.assertFalse(self.bootstrap_starts_a_payload(self.claim_path(1)),
                         "the launcher's claim keeps the payload from starting")

    def test_winerror_87_with_the_childs_claim_is_not_retried(self):
        def gone(pid):
            error = delegate.CustodyError("process already gone")
            error.winerror = 87
            raise error

        def child_owned_answer():
            self.child_claim()
            return Done()

        class Done:
            stdout = json.dumps({"ProcessId": 4242, "ReturnValue": 0})
            stderr = ""

        runner = FakeRun(self.clock, child_owned_answer)
        with unittest.mock.patch.object(delegate, "open_waitable_process", gone):
            with self.assertRaises(delegate.CustodyError) as caught:
                self.spawn(runner)
        self.assertIn("ran and ended before custody", str(caught.exception))
        self.assertEqual(len(runner.timeouts), 1, "no second launch")

    def test_winerror_87_without_a_claim_is_retried(self):
        """The launcher takes the claim before the retry, so nothing runs."""
        gone = {"n": 0}
        taken = []

        def gone_once(pid):
            gone["n"] += 1
            if gone["n"] == 1:
                error = delegate.CustodyError("process already gone")
                error.winerror = 87
                raise error
            return ("handle", pid)

        class Done:
            stdout = json.dumps({"ProcessId": 4242, "ReturnValue": 0})
            stderr = ""

        def done_and_note():
            taken.append([os.path.exists(self.claim_path(n)) for n in (1, 2)])
            return Done()

        runner = FakeRun(self.clock, done_and_note, cost=10.0)
        with unittest.mock.patch.object(delegate, "open_waitable_process",
                                        gone_once):
            pid, handle, ended = self.spawn(runner)
        self.assertEqual(pid, 4242)
        self.assertEqual(len(runner.timeouts), 2,
                         "the launcher could take the claim, so the retry is "
                         "safe; the child that never started left no claim")
        self.assertEqual(len(taken), 2, "exactly two calls")
        self.assertTrue(taken[1][0],
                        "call 2 ran only because the launcher had TAKEN claim 1")
        self.assertFalse(taken[1][1], "claim 2 belongs to the running call")
        self.assertFalse(self.bootstrap_starts_a_payload(self.claim_path(1)),
                         "a bootstrap that arrives late finds the claim taken "
                         "and starts nothing")

    def test_a_successful_call_returns_the_pid(self):
        class Done:
            stdout = json.dumps({"ProcessId": 4242, "ReturnValue": 0})
            stderr = ""
        with unittest.mock.patch.object(delegate, "open_waitable_process",
                                        lambda pid: ("handle", pid)):
            pid, handle, ended = self.spawn(FakeRun(self.clock, lambda: Done()))
        self.assertEqual(pid, 4242)

    def test_the_budget_ends_before_the_runner_wrapper_does(self):
        """The budget's message must appear before the wrapper's deadline."""
        import runner as runner_module      # the wrapper's own number
        margin = runner_module._timeout_stack().RUNNER_BREAKER_MARGIN_S
        self.assertLessEqual(delegate._WMI_TOTAL_BUDGET_S + 15, margin,
                             "the launch budget must leave the wrapper's "
                             "deadline room to report the budget")


class TestWmiSpawnRetry(unittest.TestCase):
    """Cold-start resilience for wmi_spawn_detached, settled by the claim.

    CI run 36264707350 (PR #112): the suite's FIRST real Win32_Process.Create
    returned internal_error on a freshly booted windows-latest runner while
    every later WMI spawn in the same job passed — a cold host races
    Winmgmt/PowerShell startup. An attempt with no clear answer (invocation
    error, timeout, unparseable output) is settled by its claim: when the
    launcher can create that file itself the attempt can start nothing and a
    retry is safe; when it cannot, the child owns it and is taken into custody.
    A nonzero ReturnValue is WMI's definitive answer — never retried.
    """

    def _completed(self, pid=1234, rv=0):
        return subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout=json.dumps({"ProcessId": pid, "ReturnValue": rv}),
            stderr="")

    def _spawn(self, fake_run):
        claims = os.path.join(tempfile.mkdtemp(prefix="wmi-retry-"), "claim")
        self.addCleanup(shutil.rmtree, os.path.dirname(claims),
                        ignore_errors=True)
        with unittest.mock.patch.object(delegate, "_IS_WINDOWS", True), \
                unittest.mock.patch.object(delegate.subprocess, "run", fake_run), \
                unittest.mock.patch.object(
                    delegate, "open_waitable_process",
                    lambda pid: ("handle", pid)), \
                unittest.mock.patch.object(delegate.time, "sleep"):
            return delegate.wmi_spawn_detached(
                "cmd.exe /c exit 0", tempfile.gettempdir(), claims)

    def test_transient_invocation_failure_is_retried(self):
        """An invocation error leaves no claim: the launcher takes it, retry."""
        calls = []

        def fake_run(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("cold start: the launcher could not be started")
            return self._completed()

        pid, handle, ended = self._spawn(fake_run)
        self.assertEqual(pid, 1234)
        self.assertEqual(len(calls), 2,
                         "a cold-start launcher failure must be retried")

    def test_unparseable_output_retried_then_raises(self):
        garbage = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="boom", stderr="")
        claims = os.path.join(tempfile.mkdtemp(prefix="wmi-garbage-"), "claim")
        self.addCleanup(shutil.rmtree, os.path.dirname(claims),
                        ignore_errors=True)
        with unittest.mock.patch.object(
                delegate, "_IS_WINDOWS", True), \
                unittest.mock.patch.object(
                    delegate.subprocess, "run", return_value=garbage) as m, \
                unittest.mock.patch.object(delegate.time, "sleep"):
            with self.assertRaises(delegate.CustodyError):
                delegate.wmi_spawn_detached(
                    "cmd.exe /c exit 0", tempfile.gettempdir(), claims)
        self.assertEqual(m.call_count, delegate._WMI_SPAWN_ATTEMPTS,
                         "a persistent no-answer stays fail-loud after the "
                         "bounded retries")

    def test_definitive_return_value_not_retried(self):
        """WMI answers a missing exe with ReturnValue 9 and a null pid."""
        missing = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout=json.dumps({"ReturnValue": 9, "ProcessId": None}),
            stderr="")
        claims = os.path.join(tempfile.mkdtemp(prefix="wmi-final-"), "claim")
        self.addCleanup(shutil.rmtree, os.path.dirname(claims),
                        ignore_errors=True)
        with unittest.mock.patch.object(
                delegate, "_IS_WINDOWS", True), \
                unittest.mock.patch.object(
                    delegate.subprocess, "run", return_value=missing) as m, \
                unittest.mock.patch.object(delegate.time, "sleep"):
            with self.assertRaises(delegate.CustodyError) as caught:
                delegate.wmi_spawn_detached(
                    r"C:\no\such\exe-zzz.exe", tempfile.gettempdir(), claims)
        self.assertEqual(m.call_count, 1,
                         "ReturnValue is read first, so a null pid is WMI's "
                         "definitive answer: one call, never retried")
        self.assertIn("ReturnValue=9", str(caught.exception))


class TestDetachCustodyRetry(DelegateTestBase):
    """A launch whose bootstrap cannot be opened is settled by its claim.

    PR #112 CI run 36267769104: on a cold windows-latest runner the job's
    FIRST WMI-spawned bootstrap died before OpenProcess could take a handle
    (winerror 87, invalid parameter = no such process), while every later
    detached dispatch in the same job succeeded. What may be retried is
    decided by the claim (S-FAST round 4, B1): an attempt whose claim the
    launcher itself can take started nothing, so it is respawned; an attempt
    whose claim the child owns is never respawned, whatever the answer said.
    A live-but-unopenable process (access denied) fails loud immediately.
    """

    def _gone(self, winerror=87):
        e = delegate.CustodyError(
            f"OpenProcess(2480) failed: [WinError {winerror}]")
        e.winerror = winerror
        return e

    def _dispatch(self, answers, open_side_effect, child_claim=None,
                  payload_rc=None, interrupt=False, stale_rc=None):
        """One detached dispatch; `answers` are the launch calls' results.

        `child_claim` writes a claim the way the bootstrap does BEFORE the
        launch call, as if the child had taken it first; `payload_rc` writes
        the exit code a payload that ended before custody leaves behind, named
        after attempt 1's claim; `stale_rc` plants a report from an OLD
        dispatch in the same run folder; `interrupt` raises KeyboardInterrupt
        from the launch call.
        """
        run_dir, acl_warning = delegate.create_run_dir()
        calls = []
        prefix = os.path.join(run_dir, "claim")
        claim = delegate._claim_file(prefix, 1)
        try:
            def one_wmi_call(env, command_line, remaining):
                calls.append(remaining)
                if interrupt:
                    raise KeyboardInterrupt()
                answer = answers[min(len(calls) - 1, len(answers) - 1)]
                if payload_rc is not None and answer[0] is not None:
                    # the bootstrap writes its report before it exits
                    mine = delegate._claim_file(prefix, len(calls))
                    with open(delegate._payload_rc_path(mine), "w",
                              encoding="utf-8") as handle:
                        handle.write(str(payload_rc))
                return answer

            if child_claim is not None:
                with open(claim, "w", encoding="utf-8") as handle:
                    handle.write(str(child_claim))
            if stale_rc is not None:
                with open(os.path.join(run_dir, "payload.rc"), "w",
                          encoding="utf-8") as handle:
                    handle.write(str(stale_rc))

            with unittest.mock.patch.object(
                    delegate, "_one_wmi_call", one_wmi_call), \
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
            return result, code, calls
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)

    def test_spawn_gone_at_open_is_retried(self):
        """The claim was the launcher's: that attempt started nothing."""
        result, code, calls = self._dispatch(
            [(4321, None), (4322, None)],
            [self._gone(), ("handle", 4322)], payload_rc=0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(code, delegate.EXIT_OK)
        self.assertEqual(len(calls), 2,
                         "a bootstrap gone at OpenProcess with the launcher's "
                         "claim must be respawned")

    def test_spawn_gone_retries_exhausted_fails_loud(self):
        answers = [(4321, None)] * delegate._WMI_SPAWN_ATTEMPTS
        result, code, calls = self._dispatch(
            answers, [self._gone()] * delegate._WMI_SPAWN_ATTEMPTS)
        self.assertEqual(result["status"], "internal_error")
        self.assertEqual(code, delegate.EXIT_INTERNAL)
        self.assertEqual(len(calls), delegate._WMI_SPAWN_ATTEMPTS)
        self.assertIn("attempt(s)", result["error"])

    def test_a_childs_claim_at_open_is_never_respawned(self):
        """The child owns the claim and left no exit code: a refusal, no retry."""
        result, code, calls = self._dispatch(
            [(4321, None), (4322, None)],
            [self._gone(), ("handle", 4322)], child_claim=4343)
        self.assertEqual(result["status"], "internal_error")
        self.assertEqual(code, delegate.EXIT_INTERNAL)
        self.assertEqual(len(calls), 1, "no second launch")
        self.assertIn("ran and ended before custody", result["error"])

    def test_a_child_that_ended_before_custody_is_reported(self):
        """A short payload is done before custody; its own code reports it."""
        result, code, calls = self._dispatch(
            [(4321, None), (4322, None)],
            [self._gone(), ("handle", 4322)], child_claim=4343, payload_rc=0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(code, delegate.EXIT_OK)
        self.assertEqual(result["child_exit_code"], 0)
        self.assertEqual(len(calls), 1, "no second launch of a payload that ran")

    def test_a_child_that_ended_with_a_failure_is_reported_as_failed(self):
        """The payload's own nonzero code is the dispatch's answer too."""
        result, code, calls = self._dispatch(
            [(4321, None), (4322, None)],
            [self._gone(), ("handle", 4322)], child_claim=4343, payload_rc=3)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(code, delegate.EXIT_OK)
        self.assertEqual(result["child_exit_code"], 3)
        self.assertEqual(len(calls), 1, "no second launch")

    def test_a_report_without_a_number_is_a_refusal(self):
        """An empty or unreadable report proves nothing: refuse, no retry."""
        for broken in ("", "boom", "-"):
            with self.subTest(payload_rc=broken):
                result, code, calls = self._dispatch(
                    [(4321, None), (4322, None)],
                    [self._gone(), ("handle", 4322)], child_claim=4343,
                    payload_rc=broken)
                self.assertEqual(result["status"], "internal_error")
                self.assertEqual(code, delegate.EXIT_INTERNAL)
                self.assertIn("ran and ended before custody", result["error"])
                self.assertEqual(len(calls), 1, "no second launch")

    def test_a_stale_report_cannot_report_a_new_dispatch(self):
        """A run folder is reused: an old report must never be read as ours."""
        result, code, calls = self._dispatch(
            [(4321, None), (4322, None)],
            [self._gone(), ("handle", 4322)], child_claim=4343, stale_rc=0)
        self.assertEqual(result["status"], "internal_error")
        self.assertEqual(code, delegate.EXIT_INTERNAL)
        self.assertIn("ran and ended before custody", result["error"])
        self.assertEqual(len(calls), 1, "no second launch")

    def test_an_exit_without_a_report_is_never_a_success(self):
        """The bootstrap exited 0 and no payload ran: no report, no success."""
        result, code, calls = self._dispatch(
            [(4321, None)], [("handle", 4321)])
        self.assertEqual(result["status"], "failed",
                         "a process that ended without a report proves nothing")
        self.assertEqual(code, delegate.EXIT_OK)
        self.assertEqual(result["child_exit_code"], 125,
                         "and the envelope never carries a 0 for it")
        self.assertIn("left no report", result["error"])

    def test_an_old_claim_of_the_same_name_is_never_a_success(self):
        """An old claim of the same name makes the bootstrap lose: no success."""
        result, code, calls = self._dispatch(
            [(4321, None)], [("handle", 4321)], child_claim=4343)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["child_exit_code"], 125)
        self.assertIn("left no report", result["error"])

    def test_a_report_that_differs_from_the_exit_code_wins(self):
        """The report counts, and the difference is named."""
        result, code, calls = self._dispatch(
            [(4321, None)], [("handle", 4321)], payload_rc=3)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["child_exit_code"], 3)
        self.assertIn("report says 3", result["error"])
        self.assertIn("exited 0", result["error"])

    def test_a_ctrl_c_with_no_payload_is_an_interrupt(self):
        """Ctrl-C before the claim is won: status interrupted, 130."""
        self.addCleanup(delegate._interrupted.clear)
        result, code, calls = self._dispatch([(4321, None)], [self._gone()],
                                             interrupt=True)
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(code, delegate.EXIT_INTERRUPTED)
        self.assertIn("interrupted", result["error"].lower())
        self.assertEqual(len(calls), 1, "no launch after Ctrl-C")

    def test_live_but_unopenable_process_is_never_retried(self):
        result, code, calls = self._dispatch([(4321, None)], [self._gone(5)])
        self.assertEqual(result["status"], "internal_error")
        self.assertEqual(len(calls), 1,
                         "access denied means the process is LIVE; a second "
                         "spawn would abandon it outside every custody")

    def test_the_dispatch_gives_the_launch_one_budget(self):
        """The launch is handed `time.monotonic() + budget`, never more.

        `(t + budget) - t` may land a hair above `budget` in floating point (a
        runner once saw 100.00000000000003), so one rounding step is allowed.
        """
        result, code, calls = self._dispatch(
            [(4321, None)], [("handle", 4321)], payload_rc=0)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(0 < calls[0] <= delegate._WMI_TOTAL_BUDGET_S + 1e-6,
                        "the dispatch must hand the launch one budget, "
                        f"measured on the monotonic clock (got {calls[0]})")
        self.assertGreater(calls[0], delegate._WMI_TOTAL_BUDGET_S - 10)

    @unittest.skipUnless(_IS_WINDOWS, "OpenProcess is Windows-only")
    def test_open_waitable_process_error_carries_winerror(self):
        with unittest.mock.patch.object(
                delegate._k32, "OpenProcess", return_value=None), \
                unittest.mock.patch.object(
                    delegate.ctypes, "get_last_error", return_value=87):
            with self.assertRaises(delegate.CustodyError) as ctx:
                delegate.open_waitable_process(999999)
        self.assertEqual(ctx.exception.winerror, 87)


_ONE_PAYLOAD = (
    "import sys, time\n"
    "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
    "    f.write('started\\n')\n"
    "time.sleep(1.5)\n"
)

_CHILD_ENV = {
    "PATH": os.environ.get("PATH", ""),
    "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
    "PYTHONIOENCODING": "utf-8",
}


class TestClaimRealProcesses(DelegateTestBase):
    """The claim with real processes: at most one payload, and always owned."""

    def _spec(self, run_dir, counter):
        return {
            "argv": [sys.executable, "-c", _ONE_PAYLOAD, counter],
            "cwd": run_dir,
            "env": dict(_CHILD_ENV),
            "stdout_log": os.path.join(run_dir, "stdout.log"),
            "stderr_log": os.path.join(run_dir, "stderr.log"),
        }

    @unittest.skipUnless(_IS_WINDOWS, "custody needs OpenProcess (Windows-only)")
    def test_an_answer_lost_after_create_leaves_exactly_one_payload(self):
        """The child starts and the launcher's answer is lost: one child, owned."""
        run_dir = tempfile.mkdtemp(prefix="claim-lost-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        counter = os.path.join(run_dir, "started.txt")
        spec_path = os.path.join(run_dir, "detach_spec.json")
        delegate.write_detach_spec(spec_path, self._spec(run_dir, counter))

        prefix = os.path.join(run_dir, "claim")
        started = []

        def answer_lost(env, command_line, remaining):
            # The real bootstrap starts; the launcher's answer is lost. By the
            # time a real call can time out or come back empty (seconds), the
            # child has long since claimed its file — so wait for it here.
            started.append(subprocess.Popen(command_line, env=env))
            child_claim = delegate._claim_file(prefix, 1)
            end = time.monotonic() + 20
            while not os.path.exists(child_claim) and time.monotonic() < end:
                time.sleep(0.02)
            return None, delegate.CustodyError("simulated lost answer")

        with unittest.mock.patch.object(delegate, "_one_wmi_call", answer_lost):
            pid, handle, ended = delegate._spawn_detached_payload(
                spec_path, run_dir, time.monotonic() + 60)
        try:
            claim = delegate._claim_file(prefix, 1)
            with open(claim, "r", encoding="utf-8") as stream:
                self.assertEqual(pid, int(stream.read().strip()),
                                 "the pid comes from the child's claim")
            self.assertFalse(
                os.path.exists(delegate._claim_file(prefix, 2)),
                "the child owned its claim, so no second attempt was made")
            deadline = time.monotonic() + 20
            while not os.path.exists(counter) and time.monotonic() < deadline:
                time.sleep(0.05)
            with open(counter, "r", encoding="utf-8") as stream:
                lines = stream.read().split()
            self.assertEqual(lines, ["started"],
                             "exactly one payload must ever start")
            self.assertEqual(delegate.reap_handle(handle, 15000), 0,
                             "the returned handle must be the live bootstrap")
        finally:
            for proc in started:
                proc.poll()     # reaped through the handle; keep Popen quiet
            delegate.close_process_handle(handle)

    @unittest.skipUnless(_IS_WINDOWS, "custody needs OpenProcess (Windows-only)")
    def test_a_payload_that_ended_before_custody_is_reported_not_refused(self):
        """A short payload is over before custody: its own code reports it."""
        run_dir = tempfile.mkdtemp(prefix="claim-ended-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        counter = os.path.join(run_dir, "started.txt")
        spec_path = os.path.join(run_dir, "detach_spec.json")
        delegate.write_detach_spec(spec_path, self._spec(run_dir, counter))
        prefix = os.path.join(run_dir, "claim")
        subprocess.run(
            [sys.executable, "-c", delegate._DETACH_BOOTSTRAP, spec_path,
             delegate._claim_file(prefix, 1)],
            env=dict(_CHILD_ENV), timeout=60)   # its handle is closed with it
        with open(delegate._claim_file(prefix, 1), encoding="utf-8") as stream:
            claim_pid = int(stream.read().strip())
        with unittest.mock.patch.object(
                delegate, "_one_wmi_call", lambda *a: (claim_pid, None)):
            pid, handle, ended = delegate._spawn_detached_payload(
                spec_path, run_dir, time.monotonic() + 60)
        self.assertEqual(pid, claim_pid, "the pid WMI answered with")
        self.assertIsNone(handle, "a payload that ended has no handle to wait on")
        self.assertEqual(
            ended, delegate._payload_rc_path(delegate._claim_file(prefix, 1)),
            "the report is named after the claim of the attempt that ran")
        self.assertEqual(delegate._read_payload_rc(ended), 0,
                         "the bootstrap's report carries the payload's code")
        with open(counter, encoding="utf-8") as stream:
            self.assertEqual(stream.read().split(), ["started"],
                             "exactly one payload ran")

    @unittest.skipUnless(_IS_WINDOWS, "custody needs OpenProcess (Windows-only)")
    def test_a_payload_that_could_not_start_is_reported_as_failed(self):
        """A missing exe is a payload failure with its reason, not "ran and ended"."""
        run_dir = tempfile.mkdtemp(prefix="claim-missing-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        spec_path = os.path.join(run_dir, "detach_spec.json")
        spec = self._spec(run_dir, os.path.join(run_dir, "unused.txt"))
        spec["argv"] = [r"C:\no\such\payload-mp-zzz.exe"]
        delegate.write_detach_spec(spec_path, spec)
        prefix = os.path.join(run_dir, "claim")
        done = subprocess.run(
            [sys.executable, "-c", delegate._DETACH_BOOTSTRAP, spec_path,
             delegate._claim_file(prefix, 1)],
            env=dict(_CHILD_ENV), timeout=60)
        self.assertNotEqual(done.returncode, 0,
                            "a payload that could not start is a failure")
        with open(delegate._claim_file(prefix, 1), encoding="utf-8") as stream:
            claim_pid = int(stream.read().strip())
        with unittest.mock.patch.object(
                delegate, "_one_wmi_call", lambda *a: (claim_pid, None)):
            pid, handle, ended = delegate._spawn_detached_payload(
                spec_path, run_dir, time.monotonic() + 60)
        self.assertIsNone(handle)
        self.assertEqual(delegate._read_payload_rc(ended), done.returncode,
                         "the report carries the bootstrap's failure code")
        with open(spec["stderr_log"], encoding="utf-8") as stream:
            text = stream.read()
        self.assertIn("could not start", text)
        self.assertIn("no\\such\\payload-mp-zzz.exe", text)

    def test_the_bootstrap_starts_nothing_when_the_claim_exists(self):
        """A claim already created is the child's: the bootstrap exits 125."""
        run_dir = tempfile.mkdtemp(prefix="claim-taken-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        counter = os.path.join(run_dir, "started.txt")
        spec_path = os.path.join(run_dir, "detach_spec.json")
        delegate.write_detach_spec(spec_path, self._spec(run_dir, counter))
        claim = os.path.join(run_dir, "claim-taken.json")
        with open(claim, "w", encoding="utf-8") as stream:
            stream.write("999999")
        done = subprocess.run(
            [sys.executable, "-c", delegate._DETACH_BOOTSTRAP, spec_path, claim],
            capture_output=True, timeout=60, env=dict(_CHILD_ENV))
        self.assertEqual(done.returncode, 125,
                         "a lost claim is exit 125, never 0 without a payload")
        self.assertIn(b"claim lost", done.stderr)
        # The bootstrap runs its payload synchronously (`subprocess.call`), so
        # a payload that wrongly started has already written its line here.
        self.assertFalse(os.path.exists(counter),
                         "the bootstrap must start nothing when its claim exists")
        self.assertFalse(os.path.exists(delegate._payload_rc_path(claim)),
                         "and it leaves no report that could read as success")
        with open(claim, "r", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "999999",
                             "the existing claim keeps its writer")

    def _bootstrap_with_a_reader(self, hold_seconds):
        """Run the real bootstrap while a plain reader holds its temp file.

        Python's open() takes no delete sharing, so `os.rename` of that file
        fails the way a real reader makes it fail.
        """
        run_dir = tempfile.mkdtemp(prefix="claim-reader-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        counter = os.path.join(run_dir, "started.txt")
        spec_path = os.path.join(run_dir, "detach_spec.json")
        delegate.write_detach_spec(spec_path, self._spec(run_dir, counter))
        claim = os.path.join(run_dir, "claim-1.json")
        token = claim + "~"
        with open(token, "w", encoding="utf-8") as seed:
            seed.write("1")
        reader = open(token, "rb")
        proc = subprocess.Popen(
            [sys.executable, "-c", delegate._DETACH_BOOTSTRAP, spec_path, claim],
            env=dict(_CHILD_ENV), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        try:
            time.sleep(hold_seconds)
            reader.close()
        finally:
            try:
                out, err = proc.communicate(timeout=60)
            finally:
                reader.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        return proc.returncode, err, counter, claim

    @unittest.skipUnless(_IS_WINDOWS, "the sharing rule is Windows-only")
    def test_a_rename_refused_for_one_second_still_runs_one_payload(self):
        rc, err, counter, claim = self._bootstrap_with_a_reader(1.0)
        self.assertEqual(rc, 0, err)
        deadline = time.monotonic() + 20
        while not os.path.exists(counter) and time.monotonic() < deadline:
            time.sleep(0.05)
        with open(counter, encoding="utf-8") as stream:
            self.assertEqual(stream.read().split(), ["started"],
                             "the retry made the claim: one payload")
        self.assertEqual(delegate._read_payload_rc(
            delegate._payload_rc_path(claim)), 0)

    @unittest.skipUnless(_IS_WINDOWS, "the sharing rule is Windows-only")
    def test_a_rename_refused_past_the_limit_gives_no_success(self):
        rc, err, counter, claim = self._bootstrap_with_a_reader(4.5)
        self.assertEqual(rc, 125, "no payload and no report: never 0")
        self.assertIn(b"could not be renamed into place", err)
        self.assertFalse(os.path.exists(counter), "no payload started")
        self.assertFalse(os.path.exists(delegate._payload_rc_path(claim)),
                         "and no report that could read as success")

    @unittest.skipUnless(_IS_WINDOWS, "custody needs OpenProcess (Windows-only)")
    def test_a_bootstrap_that_arrives_late_starts_nothing(self):
        """The reviewer's case: a child that claims 9 s late must start nothing.

        The launcher, with no answer, takes the claim and retries; the real
        bootstrap wakes up afterwards, finds its claim taken and starts
        nothing — so the retry never makes a second payload.
        """
        run_dir = tempfile.mkdtemp(prefix="claim-late-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        counter = os.path.join(run_dir, "started.txt")
        spec_path = os.path.join(run_dir, "detach_spec.json")
        delegate.write_detach_spec(spec_path, self._spec(run_dir, counter))
        prefix = os.path.join(run_dir, "claim")
        late = subprocess.Popen(
            [sys.executable, "-c",
             "import time; time.sleep(9)\n" + delegate._DETACH_BOOTSTRAP,
             spec_path, delegate._claim_file(prefix, 1)],
            env=dict(_CHILD_ENV), stderr=subprocess.DEVNULL)
        try:
            with unittest.mock.patch.object(
                    delegate, "_WMI_SPAWN_RETRY_BACKOFF_S", 0.0), \
                    unittest.mock.patch.object(
                        delegate, "_one_wmi_call",
                        lambda *a: (None, delegate.CustodyError("no answer"))):
                with self.assertRaises(delegate.CustodyError):
                    delegate._spawn_detached_payload(
                        spec_path, run_dir, time.monotonic() + 60)
            late.wait(timeout=60)
        finally:
            if late.poll() is None:
                late.kill()
                late.wait()
        self.assertFalse(os.path.exists(counter),
                         "a late bootstrap found its claim taken: no payload")
        self.assertFalse(
            os.path.exists(delegate._payload_rc_path(
                delegate._claim_file(prefix, 1))),
            "and it wrote no report, because it started nothing")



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
            # the launch budget is 100 s (delegate._WMI_TOTAL_BUDGET_S), so
            # this window is only a ceiling above it: a healthy launch ends it
            # in seconds, and a launcher that ended with an error ends it at
            # once (the proc.poll() branch below).
            deadline = time.time() + 120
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
