#!/usr/bin/env python3
"""core/sandbox.py: the no-write dry-run sandbox (STO-1).

A dry run writes only under the sandbox root, and a remote write is refused
before the adapter function is called, so a replay cannot post a comment, open a
PR or move a ticket. The adapter is a recorder here, so "no remote write" is an
assertion about calls that were never made.
"""
import importlib.util
import os

try:
    import _winapi
except ImportError:  # pragma: no cover - Windows-only module
    _winapi = None
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "sandbox.py"


def load():
    spec = importlib.util.spec_from_file_location("_sandbox_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return "posted"

    def post_comment(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return "posted"


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="sandbox-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_path_is_inside_the_root(self):
        box = self.mod.Sandbox(self.tmp / "sandbox")
        target = box.prepare("run-1", "out", "report.json")
        self.assertTrue(str(target).startswith(str(self.tmp / "sandbox")))
        self.assertTrue(target.parent.is_dir())

    def test_a_traversal_is_refused(self):
        box = self.mod.Sandbox(self.tmp / "sandbox")
        with self.assertRaises(self.mod.SandboxRefused):
            box.path("..", "escape.txt")
        with self.assertRaises(self.mod.SandboxRefused):
            box.path("run", "..", "..", "escape.txt")

    def test_an_absolute_part_is_refused(self):
        box = self.mod.Sandbox(self.tmp / "sandbox")
        for part in (str(self.tmp / "abs.txt"), "C:\\Windows\\x", "/etc/passwd"):
            with self.subTest(part=part):
                with self.assertRaises(self.mod.SandboxRefused):
                    box.path(part)


class DryRunTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="dryrun-"))
        self.box = self.mod.Sandbox(self.tmp / "sandbox")
        self.dry = self.mod.DryRun(self.box)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_remote_write_is_refused_before_the_adapter_runs(self):
        recorder = Recorder()
        with self.assertRaises(self.mod.DryRunRefused):
            self.dry.remote_write("comment", recorder, "OPS-1", "hello")
        self.assertEqual(recorder.calls, [])
        self.assertEqual(len(self.dry.attempts), 1)
        self.assertEqual(self.dry.attempts[0]["kind"], "comment")
        self.assertEqual(self.dry.attempts[0]["outcome"], "refused")

    def test_a_dry_run_records_no_remote_write(self):
        recorder = Recorder()
        for kind in ("comment", "pr", "transition", "push", "anchor"):
            with self.assertRaises(self.mod.DryRunRefused):
                self.dry.remote_write(kind, recorder, "x")
        self.assertEqual(self.dry.remote_writes(), [])
        self.assertEqual(recorder.calls, [])
        self.dry.assert_no_remote_writes()

    def test_a_dry_run_writes_only_under_the_sandbox_root(self):
        target = self.dry.write_file(("run-1", "plan.json"), "{}")
        self.assertTrue(target.is_file())
        self.assertTrue(str(target).startswith(str(self.tmp / "sandbox")))
        self.assertEqual(list(self.tmp.glob("*.json")), [])

    def test_a_target_outside_the_sandbox_is_refused(self):
        with self.assertRaises(self.mod.SandboxRefused):
            self.dry.write_file((str(self.tmp / "outside.json"),), "{}")

    def test_the_refusal_names_the_dry_run_and_the_target(self):
        recorder = Recorder()
        with self.assertRaises(self.mod.DryRunRefused) as ctx:
            self.dry.remote_write("comment", recorder, "OPS-1")
        self.assertIn("dry_run", str(ctx.exception))
        self.assertIn("comment", str(ctx.exception))


class RealPathTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="sandbox-real-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_linked_folder_inside_the_sandbox_cannot_escape_it(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        box = self.mod.Sandbox(self.tmp / "sandbox")
        (box.root / "logs").mkdir(parents=True)
        try:
            _winapi.CreateJunction(str(outside), str(box.root / "logs" / "escape"))
        except (ImportError, OSError):
            try:
                os.symlink(str(outside), str(box.root / "logs" / "escape"))
            except (OSError, NotImplementedError):
                self.skipTest("neither a junction nor a symlink could be made here")
        with self.assertRaises(self.mod.SandboxRefused):
            box.path("logs", "escape", "x.txt")

    def test_the_attempt_record_is_the_source_of_the_remote_write_list(self):
        box = self.mod.Sandbox(self.tmp / "sandbox")
        dry = self.mod.DryRun(box)
        with self.assertRaises(self.mod.DryRunRefused):
            dry.remote_write("comment", lambda *a, **k: None, "OPS-1")
        self.assertEqual(dry.remote_writes(), [])
        # A recorded write (no such path exists in a dry run) is reported.
        dry.attempts.append({"kind": "comment", "target": "x", "outcome": "written"})
        self.assertEqual(len(dry.remote_writes()), 1)


if __name__ == "__main__":
    unittest.main()
