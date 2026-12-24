#!/usr/bin/env python3
"""P4 (S7a-A): the stop — abort, cancel children first, read back (GOV-4).

Every process here is one this test started; the helper stands in for the
process a lane's turn blocks on, and the job object is the one the governor
started. Nothing is killed by image name and no test kills a process it did not
start.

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
SLEEP = "import time; time.sleep(30)"
#: A governor-started tree: waits for the test's go file, starts a child, and
#: records its id. The wait is a file, not a nap, so the job join is always
#: first and a loaded machine cannot reorder them.
TREE = ("import os,subprocess,sys,time\n"
        "go = sys.argv[2]\n"
        "while not os.path.exists(go):\n"
        "    time.sleep(0.01)\n"
        "child = subprocess.Popen([sys.executable,'-c','import time; "
        "time.sleep(30)'])\n"
        "open(sys.argv[1],'w').write(str(child.pid))\n"
        "time.sleep(60)\n")
#: A child of a governed process that tries to leave its job, after the join.
BREAKAWAY = ("import os,subprocess,sys,time\n"
             "go = sys.argv[2]\n"
             "while not os.path.exists(go):\n"
             "    time.sleep(0.01)\n"
             "try:\n"
             "    subprocess.Popen([sys.executable,'-c','import time; "
             "time.sleep(30)'], creationflags=0x01000000)\n"
             "except OSError as exc:\n"
             "    open(sys.argv[1],'w').write('refused %s' % "
             "getattr(exc, 'winerror', None))\n"
             "else:\n"
             "    open(sys.argv[1],'w').write('allowed')\n"
             "time.sleep(30)\n")


class Activity:
    def __init__(self, activity, turn, queued):
        self.activity = activity
        self.turn = turn
        self.queued = tuple(queued)

    @property
    def idle(self):
        return self.activity == "idle" and not self.turn and not self.queued


class LaneHost:
    """A host double: sessions with a running turn and queued prompts.

    A cancel ends the turn, and the session's `on_cancel` hook does what the
    real host does to the turn's own children — here, end the helper the test
    started.
    """

    def __init__(self):
        self.sessions = {}
        self.aborted = []
        self.cancelled = []
        self.on_cancel = {}

    def add(self, sid, turn=None, queued=()):
        self.sessions[sid] = {"turn": turn, "queued": list(queued)}
        return sid

    def activity(self, sid):
        one = self.sessions[sid]
        return Activity("busy" if one["turn"] else "idle", one["turn"],
                        one["queued"])

    def abort(self, sid, prompt_id):
        one = self.sessions[sid]
        if prompt_id not in one["queued"]:
            raise ifc.InterfaceRefused("host", "abort", ifc.REQUEST_INVALID,
                                       "not queued")
        one["queued"].remove(prompt_id)
        self.aborted.append((sid, prompt_id))
        return {"prompt_id": prompt_id, "aborted": True}

    def cancel(self, sid):
        one = self.sessions[sid]
        one["turn"] = None
        self.cancelled.append(sid)
        hook = self.on_cancel.get(sid)
        if hook is not None:
            hook()
        return {"session_id": sid, "cancelled": True}


def _wait_for(path, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"{path.name} was never written")


def _dead(pid, created, timeout=10.0):
    """Wait, bounded, until the process is gone; a job's kill is not instant."""
    end = time.time() + timeout
    while time.time() < end:
        if not stop.alive(ifc.ProcessIdentity(pid, created)):
            return True
        time.sleep(0.05)
    return False


class ReadBack(unittest.TestCase):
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
        process = subprocess.Popen([PY, "-c", script, str(marker), str(go)])
        self.started.append(process)
        stop.start(process)
        go.write_text("go", encoding="utf-8")
        return process, marker

    def test_a_lane_and_a_started_process_leave_nothing(self):
        helper = subprocess.Popen([PY, "-c", SLEEP])
        self.started.append(helper)
        created = ifc.process_creation_time(helper.pid)
        started, marker = self.start_tree()
        child_pid = int(_wait_for(marker))
        child_created = ifc.process_creation_time(child_pid)
        host = LaneHost()
        host.add("hs-lane", turn={"turn_id": "t1", "prompt_id": "p-1"},
                 queued=("p-2",))
        host.add("hs-bystander", turn={"turn_id": "t9", "prompt_id": "p-9"})
        host.on_cancel["hs-lane"] = lambda: (helper.kill(), helper.wait(10))
        observed = [{"sid": "hs-lane", "pid": helper.pid,
                     "created_at": created}]
        report = stop.stop(host, [{"sid": "hs-lane"}], observed=observed,
                           kill_started=lambda: stop.kill_tree(started))
        self.assertTrue(report["quiet"])
        self.assertEqual(host.aborted, [("hs-lane", "p-2")],
                         "the queued prompt was not aborted by id before the "
                         "cancel")
        self.assertEqual(host.cancelled, ["hs-lane"])
        self.assertTrue(_dead(helper.pid, created), "the lane's helper survived")
        self.assertTrue(_dead(child_pid, child_created),
                        "a child of the started tree survived")
        self.assertEqual(host.sessions["hs-bystander"]["turn"],
                         {"turn_id": "t9", "prompt_id": "p-9"},
                         "the unrelated session was stopped too")

    def test_a_queued_prompt_left_behind_fails_the_stop(self):
        host = LaneHost()
        host.add("hs-lane", turn={"turn_id": "t1"}, queued=("p-2",))

        def keep(sid):
            host.sessions[sid]["turn"] = None
            host.sessions[sid]["queued"].append("p-3")

        host.on_cancel["hs-lane"] = lambda: keep("hs-lane")
        with self.assertRaises(stop.StopRefused) as caught:
            stop.stop(host, [{"sid": "hs-lane"}])
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("queued", str(caught.exception))

    def test_stop_children_first_and_never_a_stranger(self):
        host = LaneHost()
        host.add("hs-parent", turn={"turn_id": "t1"}, queued=("p-1",))
        host.add("hs-child", turn={"turn_id": "t2"}, queued=("p-2",))
        sessions = [{"sid": "hs-parent", "parent_sid": None},
                    {"sid": "hs-child", "parent_sid": "hs-parent"}]
        report = stop.stop(host, sessions)
        self.assertEqual(host.cancelled, ["hs-child", "hs-parent"],
                         "the parent was cancelled before its child")
        self.assertEqual(report["settled"], ["hs-child", "hs-parent"])


class Host(unittest.TestCase):
    def test_a_lane_and_its_child_are_quiet_and_a_bystander_runs(self):
        """Row 628: the three observations before the cancel, then quiet."""
        host = LaneHost()
        helper = subprocess.Popen([PY, "-c", SLEEP])
        try:
            created = ifc.process_creation_time(helper.pid)
            host.add("hs-lane", turn={"turn_id": "t1"}, queued=("p-2",))
            host.add("hs-child", turn={"turn_id": "t2"})
            host.add("hs-bystander", turn={"turn_id": "t9"})
            host.on_cancel["hs-lane"] = lambda: (helper.kill(), helper.wait(10))
            observed = [{"sid": "hs-lane", "pid": helper.pid,
                         "created_at": created}]
            report = stop.stop(
                host, [{"sid": "hs-lane"},
                       {"sid": "hs-child", "parent_sid": "hs-lane"},
                       {"sid": "hs-bystander"}][:2], observed=observed)
            before = report["before"]["hs-lane"]
            self.assertIsNotNone(before["turn"], "no turn was observed")
            self.assertEqual(before["queued"], ["p-2"],
                             "no queued prompt was observed")
            self.assertEqual(len(before["processes"]), 1,
                             "no live helper was observed")
            self.assertTrue(report["quiet"])
            self.assertEqual(host.sessions["hs-bystander"]["turn"],
                             {"turn_id": "t9"})
        finally:
            if helper.poll() is None:
                helper.kill()
            helper.wait(timeout=10)


class Job(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-s7a-job-"))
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

    def test_a_started_tree_is_killed_and_breakaway_is_refused(self):
        marker = self.tmp / "child.pid"
        go = self.tmp / "child.go"
        parent = subprocess.Popen([PY, "-c", TREE, str(marker), str(go)])
        self.started.append(parent)
        stop.start(parent)
        go.write_text("go", encoding="utf-8")
        child_pid = int(_wait_for(marker))
        child_created = ifc.process_creation_time(child_pid)
        self.assertTrue(stop.kill_tree(parent), "the job object was not created")
        self.assertTrue(_dead(child_pid, child_created),
                        "a child of the started tree survived the job kill")
        self.assertFalse(stop.alive(ifc.ProcessIdentity(child_pid,
                                                        child_created)))
        out = self.tmp / "breakaway.txt"
        breakaway_go = self.tmp / "breakaway.go"
        governed = subprocess.Popen([PY, "-c", BREAKAWAY, str(out),
                                     str(breakaway_go)])
        self.started.append(governed)
        stop.start(governed)
        breakaway_go.write_text("go", encoding="utf-8")
        answer = _wait_for(out)
        self.assertTrue(answer.startswith("refused"),
                        f"a child of a governed process left its job: {answer}")
        self.assertTrue(stop.kill_tree(governed))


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
