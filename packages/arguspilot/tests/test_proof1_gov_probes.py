#!/usr/bin/env python3
"""GOV-1#1 and GOV-1#5, on the shipped probes command: the stop is measured and the
written record keeps the measurement; the task the installer builds restarts it.

The audit (recut rc-1) found the child's termination load-bearing for one
assertion, and a record that kept only the channel's *name* left every named test
green -- the same for a definition whose restart count and repetition trigger
were removed. So both are read from the file the `--out` flag writes, not from the
object the test made: the record of a stop carries what the probe measured (its
own pid, whether it terminated it, its method) and the task's own restart
setting; and the definition the installer builds carries RestartOnFailure and a
repetition trigger.

Red when the written record drops the probe's measurement, or when the
definition stops naming the restart that brings the governor back.
"""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402

import install_release  # noqa: E402
import probes  # noqa: E402

TOOL = gov_kit.GOV / "probes.py"
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


def release_tree(work):
    """The release folder the installer names its task over: interpreter, entry, config."""
    release = work / "release"
    (release / install_release.RUNTIME_DIR).mkdir(parents=True)
    entry = release / install_release.ENTRY
    entry.parent.mkdir(parents=True)
    (release / install_release.RUNTIME_DIR / "python.exe").write_bytes(b"a stub")
    entry.write_text("# the entry point\n", encoding="utf-8")
    (release / "config.json").write_text("{}\n", encoding="utf-8")
    return release


def still_running(pid):
    """Does this pid name a process that has not exited? (the probe's own claim)."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False,
                                int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def run_cli(work, definition):
    """The shipped command: every local channel, the stop probe, one written record."""
    roots = {name: work / name
             for name in ("state", "custody", "gov", "kimi", "claude", "tools",
                          "skills", "scratch")}
    for one in roots.values():
        one.mkdir(parents=True, exist_ok=True)
    roots_file = work / "roots.json"
    roots_file.write_text(json.dumps({key: str(value)
                                      for key, value in roots.items()}),
                          encoding="utf-8")
    definition_file = work / "definition.json"
    definition_file.write_text(json.dumps(definition), encoding="utf-8")
    out = work / "out" / "probes.json"
    done = subprocess.run(
        [sys.executable, "-B", str(TOOL), "--roots", str(roots_file),
         "--definition", str(definition_file), "--out", str(out)],
        capture_output=True, text=True, timeout=300,
        env={k: v for k, v in os.environ.items()
             if not k.upper().startswith("PYTHON")})
    return done, out


class Stop(unittest.TestCase):
    """GOV-1#1 (R20, 3.1): the agent's stop of the governor, probed and recorded."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="proof-probes-"))
        self.addCleanup(__import__("shutil").rmtree, self.work, ignore_errors=True)

    def definition(self):
        return install_release.task_definition(release_tree(self.work),
                                               principal="EXAMPLE\\lane")

    def record(self):
        """The record the command wrote, or the failure that says why not."""
        done, out = run_cli(self.work, self.definition())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(out.is_file(), "the command wrote no record at --out")
        return json.loads(out.read_text(encoding="utf-8"))

    def row(self, record, channel):
        found = [one for one in record.get("channels") or ()
                 if one.get("channel") == channel]
        self.assertEqual(len(found), 1, record.get("channels"))
        return found[0]

    def test_the_written_record_keeps_what_the_stop_measured(self):
        """Red: the record of a stop is the channel's name and nothing else."""
        stop = self.row(self.record(), "governor_stop")
        probe = stop.get("probe") or {}
        self.assertTrue(probe.get("attempted"), stop)
        self.assertIsInstance(probe.get("pid"), int, stop)
        self.assertGreater(probe["pid"], 0, stop)
        self.assertEqual(probe.get("stopped_own_child"), True, stop)
        self.assertIn("PROCESS_TERMINATE", probe.get("method") or "", stop)
        self.assertEqual(stop.get("outcome"), "possible", stop)
        self.assertEqual(sorted(stop.get("statements") or {}),
                         ["attributable", "deviation_observable", "refused"],
                         stop)
        self.assertTrue(all(stop["statements"].values()), stop)
        self.assertIn("dead-man", stop["statements"]["deviation_observable"], stop)
        self.assertIn("share this login", stop["statements"]["attributable"], stop)
        self.assertTrue(stop.get("detail"), stop)
        self.assertFalse(still_running(probe["pid"]),
                         "the record says the child was stopped and it runs")

    def test_the_written_record_keeps_the_task_s_restart_beside_the_stop(self):
        """Red: a stop is recorded with no word on whether the governor comes back."""
        stop = self.row(self.record(), "governor_stop")
        restart = stop.get("restart") or {}
        self.assertEqual(restart.get("restarts"), True, stop)
        self.assertIn("RestartOnFailure", restart.get("setting") or "", stop)
        self.assertEqual(restart.get("either_way"), True, stop)
        self.assertEqual(restart.get("registered"), False, stop)


class Restart(unittest.TestCase):
    """GOV-1#5 (GOV-1 R10): the task the installer builds restarts the governor."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="proof-restart-"))
        self.addCleanup(__import__("shutil").rmtree, self.work, ignore_errors=True)

    def test_the_definition_carries_restart_on_failure_and_a_repetition_trigger(self):
        """Red: nothing brings a governor back after it exits."""
        definition = install_release.task_definition(release_tree(self.work),
                                                     principal="EXAMPLE\\lane")
        restart = definition["settings"]["restart_on_failure"]
        self.assertGreaterEqual(int(restart["count"]), 1, definition["settings"])
        self.assertTrue(str(restart["interval"] or "").strip(), definition["settings"])
        repeats = [one for one in definition["triggers"]
                   if one.get("kind") == "repetition"]
        self.assertEqual(len(repeats), 1, definition["triggers"])
        self.assertEqual(repeats[0].get("forever"), True, repeats[0])
        self.assertTrue(str(repeats[0].get("interval") or "").strip(), repeats[0])
        self.assertEqual(definition.get("registered"), False,
                         "the task is built here and registered by the owner only")
        statement = probes.restart_statement(definition)
        self.assertEqual(statement["restarts"], True, statement)
        self.assertEqual(statement["either_way"], True, statement)


if __name__ == "__main__":
    unittest.main()
