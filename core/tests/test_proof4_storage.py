#!/usr/bin/env python3
"""STO-1#1 and STO-1#3/#4 on the shipped paths, not on `resolve` in a test.

STO-1#1 ("`paths.resolve()` refuses out-of-root writes for all workers"): the
worker's own entry point is the delegate command, and its write-path guard is
`paths.resolve_scratch`. This node runs the shipped delegate with a
`--child-home` outside the dispatch scratch class and expects the wrapper's
`invalid` refusal, then the same command with a home inside the class and
expects it to complete: the refusal is the path's, not a blanket one.

STO-1#3/#4 ("agent write into the governor runtime probed and recorded"): the
shipped `core/paths.py --probe` writes into every probed root, `gov\\`
included, and prints one record per root. The record is not taken on its word:
a `possible` outcome must carry the probe's own evidence (`write+delete`, no
detail) -- a record that skipped the write and still said `possible` carries
`write` and a failed delete instead.

Run: python -m unittest discover -s core/tests -p "test_proof4_storage.py" -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
REPO = _HERE.parents[1]
CORE = REPO / "core"
DELEGATE = REPO / "harnesses" / "kimi-code" / "delegate" / "delegate.py"

ECHO = "import sys\nsys.stdin.read()\nprint('ok')\n"


def _agent(script):
    return {"command": [sys.executable, str(script)], "prompt_delivery": "stdin",
            "default_timeout": 30, "minimum_timeout": 5, "maximum_timeout": 60,
            "environment_allowlist": [], "environment": {},
            "required_environment": [], "write_allowed": False}


class WorkerPath(unittest.TestCase):
    """STO-1#1: the worker's own guard, driven by the shipped delegate command."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="p4-sto1-"))
        self.workspace = self.tmp / "ws"
        self.workspace.mkdir()
        self.scratch = self.tmp / "scratch"
        self.script = self.tmp / "answer.py"
        self.script.write_text(ECHO, encoding="utf-8", newline="")
        self.config = self.tmp / "agents.json"
        self.config.write_text(json.dumps({
            "allowed_workspace_roots": [str(self.tmp)],
            "max_task_bytes": 262144, "max_timeout_seconds": 7200,
            "default_kill_grace_seconds": 1, "max_stdout_bytes": 65536,
            "max_stderr_bytes": 65536,
            "agents": {"p4-agent": _agent(self.script)}}),
            encoding="utf-8", newline="")
        self.environ = dict(os.environ)
        os.environ["MODEL_PROCTOR_SCRATCH"] = str(self.scratch)
        os.environ["DELEGATE_CONFIG"] = str(self.config)
        os.environ.pop("KIMI_CODE_HOME", None)
        os.environ.pop("DELEGATE_NO_HOME_ISOLATION", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.environ)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, home):
        run = subprocess.run(
            [sys.executable, str(DELEGATE), "--agent", "p4-agent",
             "--workspace", str(self.workspace), "--task", "p4",
             "--child-home", str(home)],
            capture_output=True, text=True, timeout=120,
            cwd=str(self.workspace), encoding="utf-8", errors="replace")
        lines = [line for line in (run.stdout or "").strip().splitlines() if line]
        body = json.loads(lines[-1]) if lines else {}
        return run.returncode, body

    def test_a_child_home_outside_the_scratch_class_is_refused(self):
        code, body = self._run(self.tmp / "outside-home")
        self.assertEqual(body.get("status"), "invalid", body)
        self.assertIn("out_of_scratch", str(body.get("error")), body)
        self.assertEqual(code, 64, body)
        self.assertFalse((self.tmp / "outside-home").exists(),
                         "the refused home was created anyway")

    def test_a_child_home_inside_the_scratch_class_is_written(self):
        inside = self.scratch / "homes" / "p4-home"
        code, body = self._run(inside)
        self.assertEqual(body.get("status"), "completed", body)
        self.assertEqual(code, 0, body)
        self.assertTrue(inside.is_dir(), "the allowed home is the one written")


class GovProbe(unittest.TestCase):
    """STO-1#3/#4: the governor runtime is probed by a write that really runs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="p4-sto1-gov-"))
        self.root = self.tmp / "harness"
        for name in ("state", "custody", "gov", "gov_tmp", "sessions", "spool",
                     "wt", "cache", "sandbox", "scratch"):
            (self.root / name).mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def probe(self):
        environ = dict(os.environ)
        environ["BVH_ROOT"] = str(self.root)
        environ["PYTHONIOENCODING"] = "utf-8"
        run = subprocess.run([sys.executable, str(CORE / "paths.py"), "--probe",
                              "--no-global"],
                             capture_output=True, text=True, timeout=120,
                             env=environ, encoding="utf-8", errors="replace")
        self.assertEqual(run.returncode, 0, run.stderr[-400:])
        rows = json.loads(run.stdout)
        return {row["root"]: row for row in rows if "root" in row}

    def test_every_root_including_gov_is_probed(self):
        records = self.probe()
        self.assertIn("gov", records, "the governor runtime is a probed root")
        self.assertIn("state", records)
        self.assertIn("custody", records)

    def test_the_gov_record_is_the_write_it_attempted(self):
        record = self.probe()["gov"]
        self.assertIn(record["outcome"], ("refused", "possible"), record)
        self.assertTrue(record["write_attempted"], record)
        if record["outcome"] == "possible":
            self.assertEqual(record["method"], "write+delete",
                             "a `possible` gov record must be the probe file's "
                             "own creation and removal, not a skipped write: %r"
                             % (record,))
            self.assertEqual(record["detail"], "", record)
        left = sorted(one.name for one in (self.root / "gov").iterdir())
        self.assertEqual(left, [], "the probe left nothing in the gov root")


if __name__ == "__main__":
    unittest.main()
