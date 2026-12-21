#!/usr/bin/env python3
"""scripts/lock_release.py: the one ACL of the plan (STO-1, 5.1 STO-1 row).

Three tries on a temporary directory, never on a real governor release:
  * a control file that is not locked is written (works);
  * a locked file is not written, deleted or renamed (refused);
  * a locked file that also carries OWNER RIGHTS full control is not written
    (refused) -- deny wins over the allow ACEs.

The set counts as applied only when a write attempt was refused. The plan says
the CI runner is elevated and a different result there is recorded, not failed:
on an elevated runner the refusals are recorded as `possible` and the test keeps
the record instead of asserting the refusal.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "lock_release.py"

_IS_WINDOWS = sys.platform == "win32"


def load_lock():
    spec = importlib.util.spec_from_file_location("_lock_release_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def running_elevated():
    if not _IS_WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


@unittest.skipUnless(_IS_WINDOWS, "the release lock is an icacls ACL")
class ReleaseLockTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_lock()
        self.tmp = Path(tempfile.mkdtemp(prefix="lock-release-"))
        self.release = self.tmp / "release"
        self.release.mkdir()
        (self.release / "governor.py").write_text("print('hi')\n", encoding="utf-8")
        (self.release / "version.txt").write_text("1\n", encoding="utf-8")
        self.control = self.tmp / "control"
        self.control.mkdir()
        self.owner_file = self.release / "owner-rights.txt"
        self.owner_file.write_text("before\n", encoding="utf-8")
        self.mod.grant_full_control(self.owner_file)
        self.locked = False
        self.elevated = running_elevated()

    def tearDown(self):
        if self.locked:
            self.mod.remove_lock(self.release)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _lock(self):
        result = self.mod.set_lock(self.release)
        self.locked = True
        return result

    def test_control_file_is_written(self):
        (self.control / "control.json").write_text("{}", encoding="utf-8")
        self.assertEqual((self.control / "control.json").read_text(encoding="utf-8"), "{}")

    def test_locked_file_is_refused(self):
        result = self._lock()
        self.assertTrue(result["acl_applied"])
        self.assertIn(result["probe"]["outcome"], ("refused", "possible"))
        if self.elevated:
            # Plan 5.1 STO-1 row: the CI runner is elevated; a different result
            # there is recorded, not failed (S7a's run on the real release
            # files decides).
            self.assertEqual(result["set"], result["probe"]["outcome"] == "refused", result)
            return
        self.assertEqual(result["probe"]["outcome"], "refused", result)
        with self.assertRaises(PermissionError):
            (self.release / "new.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(PermissionError):
            (self.release / "governor.py").write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            (self.release / "governor.py").unlink()
        with self.assertRaises(PermissionError):
            (self.release / "governor.py").rename(self.release / "renamed.py")

    def test_locked_file_with_owner_rights_full_control_is_refused(self):
        result = self._lock()
        self.assertTrue(result["acl_applied"])
        self.assertIn(result["owner_probe"]["outcome"], ("possible", "refused"), result)
        if self.elevated:
            return
        self.assertEqual(result["owner_probe"]["outcome"], "refused", result)
        with self.assertRaises(PermissionError):
            self.owner_file.write_text("after\n", encoding="utf-8")

    def test_set_only_counts_when_a_write_was_refused(self):
        result = self._lock()
        self.assertEqual(result["set"], result["probe"]["outcome"] == "refused", result)
        if not self.elevated:
            self.assertEqual(result["probe"]["outcome"], "refused")
        elif not result["set"]:
            self.assertTrue(result["reason"])

    def test_deny_ace_is_read_back(self):
        result = self._lock()
        self.assertTrue(result["acl_applied"])
        acl = subprocess.run(["icacls", str(self.release)],
                             capture_output=True, text=True)
        self.assertIn("(DENY)", acl.stdout.upper(), acl.stdout)

    def test_remove_lock_restores_writes(self):
        self._lock()
        self.mod.remove_lock(self.release)
        self.locked = False
        (self.release / "after-unlock.txt").write_text("ok", encoding="utf-8")
        (self.release / "governor.py").write_text("edited\n", encoding="utf-8")

    def test_principal_defaults_to_the_current_login(self):
        principal = self.mod.current_principal()
        self.assertTrue(principal)
        domain = os.environ.get("USERDOMAIN")
        if domain:
            self.assertTrue(principal.startswith(domain + "\\"), principal)


if __name__ == "__main__":
    unittest.main()
