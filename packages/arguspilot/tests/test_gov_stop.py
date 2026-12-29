#!/usr/bin/env python3
"""P4 (S7a-A): the stop — abort, cancel children first, read back (GOV-4).

Quiet is not "no exception": it is every session **read successfully and idle**
and nothing left of any started tree, by job and by the recorded tree. A failed
read is never quiet, a failed job kill is never quiet, and a stop goes on after
a failure and reports all of them.

Every process here is one this test started, through `stop.start` (suspended,
joined, proven in the job, resumed); nothing is killed by image name.

Run: python -m unittest discover -s packages/arguspilot/tests -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _support import PKG, REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(PKG / "gov"))

import interfaces as ifc  # noqa: E402
import stop  # noqa: E402

PY = sys.executable
SLEEP = "import time; time.sleep(60)"
#: A governor-started tree: waits for the go file, starts a child, records it.
TREE = ("import os,subprocess,sys,time\n"
        "go = sys.argv[2]\n"
        "while not os.path.exists(go):\n"
        "    time.sleep(0.01)\n"
        "child = subprocess.Popen([sys.executable,'-c','import time; "
        "time.sleep(60)'])\n"
        "open(sys.argv[1],'w').write(str(child.pid))\n"
        "time.sleep(60)\n")
BREAKAWAY = ("import os,subprocess,sys,time\n"
             "go = sys.argv[2]\n"
             "while not os.path.exists(go):\n"
             "    time.sleep(0.01)\n"
             "try:\n"
             "    subprocess.Popen([sys.executable,'-c','import time; "
             "time.sleep(60)'], creationflags=0x01000000)\n"
             "except OSError as exc:\n"
             "    open(sys.argv[1],'w').write('refused %s' % "
             "getattr(exc, 'winerror', None))\n"
             "else:\n"
             "    open(sys.argv[1],'w').write('allowed')\n"
             "time.sleep(60)\n")


class Record:
    def __init__(self, activity="idle", last_turn_outcome=None):
        self.activity = activity
        self.last_turn_outcome = last_turn_outcome


class Queue:
    def __init__(self, queued=(), active=None):
        self.queued = tuple(queued)
        self.active = active


class Outcome:
    def __init__(self, state, detail="", code=None, host_code=None):
        self.state = state
        self.detail = detail
        self.code = code
        self.host_code = host_code


class Gone(Exception):
    code = ifc.KEY_LOOKUP_MISSING


class LaneHost:
    """A host double: activity, queue, abort and cancel, one hook each."""

    def __init__(self):
        self.sessions = {}
        self.aborted = []
        self.cancelled = []
        self.on_cancel = {}
        self.fail_cancel = set()
        self.fail_read = set()
        self.gone = set()
        self.abort_refusal = {}

    def add(self, sid, activity="turn", queued=(), outcome="completed"):
        self.sessions[sid] = {"activity": activity, "queued": list(queued),
                              "outcome": outcome}
        return sid

    def session(self, sid):
        if sid in self.fail_read:
            raise RuntimeError("the read failed")
        if sid in self.gone:
            raise Gone("the session is gone")
        one = self.sessions[sid]
        return Record(one["activity"], one["outcome"])

    def prompts(self, sid):
        one = self.sessions[sid]
        return Queue(one["queued"])

    def abort(self, sid, prompt_id):
        one = self.sessions[sid]
        if sid in self.abort_refusal:
            code, host_code = self.abort_refusal[sid]
            if prompt_id in one["queued"]:
                one["queued"].remove(prompt_id)   # the host dropped it anyway
            return Outcome("not_done", "the host refused the abort",
                           code=code, host_code=host_code)
        if prompt_id not in one["queued"]:
            return Outcome("not_done", "not queued")
        one["queued"].remove(prompt_id)
        self.aborted.append((sid, prompt_id))
        return Outcome("done")

    def cancel(self, sid):
        one = self.sessions[sid]
        self.cancelled.append(sid)
        if sid in self.fail_cancel:
            return Outcome("not_done", "the host refused the cancel")
        one["activity"] = "idle"
        hook = self.on_cancel.get(sid)
        if hook is not None:
            hook()
        return Outcome("done")


def _wait_for(path, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"{path.name} was never written")


def _dead(pid, created, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if not stop.alive(ifc.ProcessIdentity(pid, created)):
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s7a-stop-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.started = []

    def tearDown(self):
        for process in self.started:
            try:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
            except Exception:
                pass

    def start_tree(self, script=TREE, name="child.pid"):
        marker = self.tmp / name
        go = self.tmp / (name + ".go")
        process = stop.start([PY, "-c", script, str(marker), str(go)])
        self.started.append(process)
        go.write_text("go", encoding="utf-8")
        return process, marker


class ReadBack(Base):
    def test_a_lane_and_a_started_process_leave_nothing(self):
        helper = subprocess.Popen([PY, "-c", SLEEP])
        self.started.append(helper)
        created = ifc.process_creation_time(helper.pid)
        started, marker = self.start_tree()
        child_pid = int(_wait_for(marker))
        child_created = ifc.process_creation_time(child_pid)
        host = LaneHost()
        host.add("hs-lane", activity="turn", queued=("p-2",))
        host.add("hs-bystander", activity="turn")
        host.on_cancel["hs-lane"] = lambda: (helper.kill(), helper.wait(10))
        observed = [{"sid": "hs-lane", "pid": helper.pid,
                     "created_at": created}]
        report = stop.stop(host, [{"sid": "hs-lane"}], observed=observed,
                           kill_started=lambda: stop.kill_tree(started),
                           wait=lambda seconds: None, deadline_s=1.0)
        self.assertTrue(report["quiet"])
        self.assertEqual(host.aborted, [("hs-lane", "p-2")])
        self.assertEqual(report["before"]["hs-lane"]["read"], "ok")
        self.assertEqual(report["before"]["hs-lane"]["queued"], ["p-2"])
        self.assertEqual(len(report["before"]["hs-lane"]["processes"]), 1)
        self.assertTrue(_dead(helper.pid, created), "the lane's helper survived")
        self.assertTrue(_dead(child_pid, child_created),
                        "a child of the started tree survived")
        self.assertEqual(host.sessions["hs-bystander"]["activity"], "turn",
                         "the unrelated session was stopped too")

    def test_an_unreadable_session_is_never_quiet(self):
        host = LaneHost()
        host.add("hs-lane", activity="turn")
        host.fail_read.add("hs-lane")
        with self.assertRaises(stop.StopRefused) as caught:
            stop.stop(host, [{"sid": "hs-lane"}], wait=lambda seconds: None,
                      deadline_s=0.5)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("its read failed", str(caught.exception))

    def test_a_failed_cancel_does_not_abandon_the_rest(self):
        host = LaneHost()
        host.add("hs-lane", activity="turn", queued=("p-1",))
        host.add("hs-child", activity="idle")
        host.fail_cancel.add("hs-lane")
        with self.assertRaises(stop.StopRefused) as caught:
            stop.stop(host, [{"sid": "hs-lane"},
                             {"sid": "hs-child", "parent_sid": "hs-lane"}],
                      wait=lambda seconds: None, deadline_s=1.0)
        self.assertEqual(host.cancelled[:2], ["hs-child", "hs-lane"],
                         "the stop abandoned the rest after one failure")
        self.assertEqual(host.aborted, [("hs-lane", "p-1")])
        self.assertIn("hs-lane", str(caught.exception))

    def test_a_confirmed_gone_session_counts_as_stopped(self):
        host = LaneHost()
        host.add("hs-lane", activity="idle")
        host.add("hs-child", activity="idle")
        host.fail_cancel.add("hs-child")
        host.gone.add("hs-child")
        report = stop.stop(host, [{"sid": "hs-lane"},
                                  {"sid": "hs-child",
                                   "parent_sid": "hs-lane"}],
                           wait=lambda seconds: None)
        self.assertTrue(report["quiet"])

    def test_a_refused_abort_is_not_quiet_even_with_an_empty_queue(self):
        """Any abort answer but 40402 leaves the queued work unknown."""
        host = LaneHost()
        host.add("hs-lane", activity="turn", queued=("p-1",))
        host.abort_refusal["hs-lane"] = (ifc.REQUEST_INVALID, 50001)
        with self.assertRaises(stop.StopRefused) as caught:
            stop.stop(host, [{"sid": "hs-lane"}], wait=lambda seconds: None,
                      deadline_s=0.0)
        self.assertIn("the abort of p-1 was refused", str(caught.exception))

    def test_a_40402_abort_is_the_prompt_already_gone(self):
        host = LaneHost()
        host.add("hs-lane", activity="turn", queued=("p-1",))
        host.abort_refusal["hs-lane"] = (ifc.KEY_LOOKUP_MISSING, 40402)
        report = stop.stop(host, [{"sid": "hs-lane"}], wait=lambda seconds: None)
        self.assertTrue(report["quiet"])
        self.assertEqual(report["abort_refusals"], [])

    def test_a_session_still_busy_after_the_cancel_is_not_quiet(self):
        host = LaneHost()
        host.add("hs-lane", activity="turn")

        def keep_running():
            host.sessions["hs-lane"]["activity"] = "turn"

        host.on_cancel["hs-lane"] = keep_running
        with self.assertRaises(stop.StopRefused) as caught:
            stop.stop(host, [{"sid": "hs-lane"}], wait=lambda seconds: None,
                      deadline_s=0.5)
        self.assertIn("activity 'turn'", str(caught.exception))

    def test_a_failed_job_kill_is_never_quiet(self):
        host = LaneHost()
        host.add("hs-lane", activity="turn")
        with self.assertRaises(stop.StopRefused) as caught:
            stop.stop(host, [{"sid": "hs-lane"}], wait=lambda seconds: None,
                      kill_started=lambda: False)
        self.assertIn("a job kill was not confirmed", str(caught.exception))

    def test_children_first_and_a_stranger_untouched(self):
        host = LaneHost()
        host.add("hs-parent", activity="turn", queued=("p-1",))
        host.add("hs-child", activity="turn", queued=("p-2",))
        report = stop.stop(host, [{"sid": "hs-parent", "parent_sid": None},
                                  {"sid": "hs-child",
                                   "parent_sid": "hs-parent"}],
                           wait=lambda seconds: None, deadline_s=1.0)
        self.assertEqual(host.cancelled[:2], ["hs-child", "hs-parent"])
        self.assertEqual(report["settled"], ["hs-child", "hs-parent"])


class Job(Base):
    def test_a_started_tree_is_killed_and_breakaway_is_refused(self):
        parent, marker = self.start_tree()
        child_pid = int(_wait_for(marker))
        child_created = ifc.process_creation_time(child_pid)
        self.assertTrue(stop.in_job(parent),
                        "the started process is not in its job")
        self.assertTrue(stop.kill_tree(parent), "the job object was not created")
        self.assertTrue(_dead(child_pid, child_created),
                        "a child of the started tree survived the job kill")
        out = self.tmp / "breakaway.txt"
        governed, _marker = None, None
        go = self.tmp / "breakaway.go"
        governed = stop.start([PY, "-c", BREAKAWAY, str(out), str(go)])
        self.started.append(governed)
        go.write_text("go", encoding="utf-8")
        answer = _wait_for(out)
        self.assertTrue(answer.startswith("refused"),
                        f"a child of a governed process left its job: {answer}")
        self.assertTrue(stop.kill_tree(governed))

    def test_a_process_that_cannot_be_joined_is_ended_and_refused(self):
        original = stop.in_job
        stop.in_job = lambda process: False
        try:
            with self.assertRaises(stop.StopRefused) as caught:
                stop.start([PY, "-c", SLEEP])
        finally:
            stop.in_job = original
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)

    def test_a_suspended_start_puts_the_child_in_the_job(self):
        parent, marker = self.start_tree()
        child_pid = int(_wait_for(marker))
        child_created = ifc.process_creation_time(child_pid)
        self.assertTrue(stop.in_job(parent))
        self.assertTrue(stop.kill_tree(parent))
        self.assertTrue(_dead(child_pid, child_created))


class Target(unittest.TestCase):
    def test_a_stop_by_image_name_and_a_bash_number_are_refused(self):
        with self.assertRaises(stop.StopRefused) as caught:
            stop.target("python.exe")
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        with self.assertRaises(stop.StopRefused) as caught:
            stop.target(4321)
        self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)
        self.assertIn("Git Bash", str(caught.exception))
        identity = ifc.ProcessIdentity(os.getpid(),
                                       ifc.process_creation_time(os.getpid()))
        self.assertIs(stop.target(identity), identity)

    def test_an_unreadable_creation_time_is_not_alive(self):
        identity = ifc.ProcessIdentity(os.getpid(), None)
        self.assertFalse(stop.alive(identity))


class Faults(Base):
    """K1 and K2: what a stop must not call quiet."""

    def test_k1_a_process_whose_creation_time_is_unreadable_is_not_quiet(self):
        helper = subprocess.Popen([PY, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (helper.kill(), helper.wait(10)))
        host = LaneHost()
        host.add("hs-lane", activity="idle")
        observed = [{"sid": "hs-lane", "pid": helper.pid,
                     "created_at": "1344"}]
        real = ifc.process_creation_time
        ifc.process_creation_time = lambda pid: None
        try:
            with self.assertRaises(stop.StopRefused) as caught:
                stop.stop(host, [{"sid": "hs-lane"}], observed=observed,
                          wait=lambda seconds: None, deadline_s=0.5)
        finally:
            ifc.process_creation_time = real
        self.assertIn("creation time cannot be read", str(caught.exception))

    def test_k2_a_job_that_answers_none_is_not_quiet(self):
        host = LaneHost()
        host.add("hs-lane", activity="idle")
        with self.assertRaises(stop.StopRefused) as caught:
            stop.stop(host, [{"sid": "hs-lane"}], wait=lambda seconds: None,
                      deadline_s=0.5, kill_started=lambda: None)
        self.assertIn("job kill was not confirmed", str(caught.exception))
