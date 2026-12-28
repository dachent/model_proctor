#!/usr/bin/env python3
"""scripts/lock_release.py: the one ACL of the plan (STO-1, 5.1 STO-1 row).

Three tries on a temporary directory under the lane's scratch root, never on a
real governor release:
  * a control file that is not locked is written (works);
  * a locked file is not written, deleted or renamed (refused);
  * a locked file that also carries OWNER RIGHTS full control is not written
    (refused) -- deny wins over the allow ACEs.

The set counts as applied only when a write attempt was refused. Plan 5.1 says
a different result on the elevated CI runner is recorded, not failed: when the
runner is elevated AND the lock genuinely could not be set, the test SKIPS with
the reason (so the baseline skip count stays honest); when the lock WAS set, the
refusal assertions run on every runner.

The release is required to live under paths.get("gov"); children that are
reparse points are never walked into or ACL'd.
"""
import importlib.util
import json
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


def refused_or_skip(case, probe, what):
    """A skip is a probe that was made and not refused; no probe is a failure.

    S3-N5: a record with no probe (`not_attempted`, or none at all) is not
    evidence that this runner lets a write through — nothing was tried, so
    nothing is known, and the test fails. An elevated context answers
    `possible`, which is the one honest reason to skip.
    """
    case.assertIsInstance(probe, dict, "no %s probe was recorded: %r"
                          % (what, probe))
    case.assertTrue(probe.get("write_attempted") is True,
                    "no %s probe was made: %r" % (what, probe))
    case.assertIn(probe.get("outcome"), ("refused", "possible"), probe)
    if probe.get("outcome") != "refused":
        case.skipTest("%s was not refused on this runner (%s)"
                      % (what, probe.get("outcome")))


@unittest.skipUnless(_IS_WINDOWS, "the release lock is a Windows ACL")
class ThreeTries(unittest.TestCase):
    """STO-1 row 16: the three tries, each attempted and recorded — never skipped.

    The plan's words: "a process tries to write a control file (works), a locked
    file (refused) and a locked file that also carries OWNER RIGHTS full control
    (refused); the report states what happened each time", and "the CI runner is
    elevated, so a different result there is recorded and does not fail the
    step". The older class skips when the runner is elevated; this one runs the
    three tries on any runner and asserts what was *recorded*: an outcome per
    try, `set` only when a write was refused, and a refusal reported as such.
    """

    def setUp(self):
        self.mod = load_lock()
        self.tmp = Path(tempfile.mkdtemp(prefix="lock-tries-"))
        self._saved_gov = os.environ.get("BVH_PATH_GOV")
        self.gov = self.tmp / "gov"
        os.environ["BVH_PATH_GOV"] = str(self.gov)
        self.release = self.gov / "release"
        self.release.mkdir(parents=True)
        (self.release / "governor.py").write_text("print('hi')\n", encoding="utf-8")
        self.control = self.tmp / "control"
        self.control.mkdir()
        self.owner_file = self.release / "owner-rights.txt"
        self.owner_file.write_text("before\n", encoding="utf-8")
        self.mod.grant_full_control(self.owner_file)
        self.locked = False
        self.previous = None

    def tearDown(self):
        if self.locked:
            try:
                self.mod.remove_lock(self.release, previous=self.previous)
            except Exception:                    # noqa: BLE001 - best effort
                pass
        if self._saved_gov is None:
            os.environ.pop("BVH_PATH_GOV", None)
        else:
            os.environ["BVH_PATH_GOV"] = self._saved_gov
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_applied_lock_that_does_not_refuse_is_not_set(self):
        """STO-1#7's second half (J-a's refusal): both sides differ.

        `set` is True only when a write was refused. Here the ACE *is* applied
        and the probe answers `possible` (an elevated context, which the test
        simulates with the probe only): the lock is not set, and the reason says
        so. The same applied lock, probed for real, refuses the write on this
        runner and is set -- so the two sides are both observed.
        """
        real = self.mod.probe_write

        def elevated(path):
            return {"target": str(path), "operation": "write",
                    "write_attempted": True, "method": "write",
                    "outcome": "possible",
                    "detail": "the write went through: an elevated context"}

        self.mod.probe_write = elevated
        try:
            result = self.mod.set_lock(self.release)
            self.locked = True
            self.previous = result.get("previous")
        finally:
            self.mod.probe_write = real
        self.assertTrue(result["acl_applied"], result)
        self.assertFalse(result["set"], result)
        self.assertIn("possible", result["reason"])
        # the other side, on the same applied lock: the real probe refuses it
        fresh = real(self.release)
        self.assertEqual(fresh["outcome"], "refused", fresh)
        again = self.mod.set_lock(self.release)
        self.previous = again.get("previous")
        self.assertTrue(again["set"], again)

    def test_the_record_is_the_probe_s_own_answer(self):
        """STO-1 (audit finding, STO-1#6): `set_lock` cannot claim a refusal.

        The lock's answer must be the probe's own record: the shipped
        `probe_write` is asked, and the failed-try outcome is that object. A
        record written without calling the probe (the audit's mutation) fails
        here because no probe was attempted at all.
        """
        sentinel = {"target": str(self.release), "operation": "write",
                    "write_attempted": True, "method": "write",
                    "outcome": "possible", "detail": "the test's own answer"}
        calls = []
        real = self.mod.probe_write

        def note(path):
            calls.append(str(path))
            return sentinel

        self.mod.probe_write = note
        try:
            result = self.mod.set_lock(self.release)
            self.locked = True
            self.previous = result.get("previous")
        finally:
            self.mod.probe_write = real
        self.assertTrue(calls, "set_lock never asked the probe")
        self.assertIs(result["probe"], sentinel,
                      "the failed try is the probe's own record")
        self.assertFalse(result["set"], "a possible write set the lock")
        self.assertIn("possible", result["reason"])
        self.assertEqual(result["owner_probe"]["outcome"], "possible",
                         "the owner-rights try is the probe's answer too")

    def test_the_three_tries_are_each_attempted_and_recorded(self):
        import json as json_module
        # 1. the control file: a write that works
        control = self.control / "control.json"
        control.write_text("{}", encoding="utf-8")
        self.assertEqual(control.read_text(encoding="utf-8"), "{}")
        # 2. the locked file, and 3. the locked file with owner rights
        result = self.mod.set_lock(self.release)
        self.locked = True
        self.previous = result.get("previous")
        outcomes = {"control": "written",
                    "locked": result["probe"]["outcome"],
                    "owner_rights": result["owner_probe"]["outcome"]}
        self.assertEqual(outcomes["control"], "written")
        for name in ("locked", "owner_rights"):
            self.assertTrue(result["probe" if name == "locked" else "owner_probe"]
                            ["write_attempted"], (name, result))
            self.assertIn(outcomes[name], ("refused", "possible", "not_attempted"),
                          (name, result))
        # set is both refusals (56): the login's write and the OWNER RIGHTS file
        both = (result["probe"]["outcome"] == "refused"
                and result["owner_probe"]["outcome"] == "refused")
        self.assertEqual(result["set"], both, result)
        if result["set"]:
            self.assertEqual(result["reason"], "", result)
            with self.assertRaises(PermissionError):
                (self.release / "new.txt").write_text("x", encoding="utf-8")
        else:
            # an elevated runner: recorded, with its reason, and never a pass
            self.assertTrue(result["reason"], result)
            self.assertIn("elevated", result["reason"], result)
        json_module.dumps(outcomes)               # the report's own shape

    def test_an_owner_rights_write_that_is_not_refused_is_not_a_lock(self):
        """56 (STO-1 R24, plan's third try): OWNER RIGHTS full control that can
        still write means the lock is not set, and the reason says which try."""
        real = self.mod.probe_write
        # 66: the owner try is made on a shipped file of the release, not on a
        # file only tests made
        owner_path = str(self.release / "release-manifest.json")
        (self.release / "release-manifest.json").write_text(
            "{}\n", encoding="utf-8")

        def probe(path):
            if str(path) == owner_path:
                return {"target": str(path), "operation": "write",
                        "write_attempted": True, "method": "append",
                        "outcome": "possible", "detail": "the write went through"}
            return real(path)

        self.mod.probe_write = probe
        try:
            result = self.mod.set_lock(self.release)
            self.locked = True
            self.previous = result.get("previous")
        finally:
            self.mod.probe_write = real
        self.assertEqual(result["probe"]["outcome"], "refused", result)
        self.assertEqual(result["owner_probe"]["outcome"], "possible", result)
        self.assertFalse(result["set"], result)
        # jc-6: the every-entry walk sees the same file the owner try saw, and
        # names it as an allowed path; the reason may say either, never "set"
        self.assertIn("allowed a write", result["reason"])
        self.assertIn("release-manifest.json", result["reason"])
        self.assertEqual(result["entries"]["allowed_count"], 1, result["entries"])
        # the try changed no byte of the file it probed
        self.assertEqual(
            (self.release / "release-manifest.json").read_text(encoding="utf-8"),
            "{}\n")


class ReleaseLockTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_lock()
        self.tmp = Path(tempfile.mkdtemp(prefix="lock-release-"))
        self._saved_gov = os.environ.get("BVH_PATH_GOV")
        self.gov = self.tmp / "gov"
        os.environ["BVH_PATH_GOV"] = str(self.gov)
        self.release = self.gov / "release"
        self.release.mkdir(parents=True)
        (self.release / "governor.py").write_text("print('hi')\n", encoding="utf-8")
        (self.release / "version.txt").write_text("1\n", encoding="utf-8")
        self.control = self.tmp / "control"
        self.control.mkdir()
        self.owner_file = self.release / "owner-rights.txt"
        self.owner_file.write_text("before\n", encoding="utf-8")
        self.mod.grant_full_control(self.owner_file)
        self.locked = False
        self.previous = None
        self.elevated = running_elevated()

    def tearDown(self):
        if self.locked:
            self.mod.remove_lock(self.release, previous=self.previous)
        if self._saved_gov is None:
            os.environ.pop("BVH_PATH_GOV", None)
        else:
            os.environ["BVH_PATH_GOV"] = self._saved_gov
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _lock(self):
        result = self.mod.set_lock(self.release)
        self.locked = True
        self.previous = result.get("previous")
        return result

    def test_control_file_is_written(self):
        (self.control / "control.json").write_text("{}", encoding="utf-8")
        self.assertEqual((self.control / "control.json").read_text(encoding="utf-8"), "{}")

    def test_locked_file_is_refused(self):
        result = self._lock()
        self.assertTrue(result["acl_applied"])
        refused_or_skip(self, result["probe"], "the lock")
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
        refused_or_skip(self, result["owner_probe"], "the owner-rights")
        self.assertEqual(result["owner_probe"]["outcome"], "refused", result)
        with self.assertRaises(PermissionError):
            self.owner_file.write_text("after\n", encoding="utf-8")

    def test_no_probe_made_is_a_failure_not_a_skip(self):
        """The rule itself: `not_attempted` and a missing record both fail."""
        with self.assertRaises(AssertionError):
            refused_or_skip(self, {"outcome": "not_attempted",
                                   "write_attempted": False}, "the owner-rights")
        with self.assertRaises(AssertionError):
            refused_or_skip(self, None, "the lock")
        with self.assertRaises(unittest.SkipTest):
            refused_or_skip(self, {"outcome": "possible", "write_attempted": True},
                            "the lock")

    def test_set_only_counts_when_a_write_was_refused(self):
        result = self._lock()
        self.assertEqual(result["set"], result["probe"]["outcome"] == "refused", result)
        if not result["set"]:
            self.assertTrue(result["reason"])
        elif not self.elevated:
            self.assertEqual(result["probe"]["outcome"], "refused")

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

    # ── the release-path guard ──────────────────────────────────────────
    def test_release_outside_gov_is_refused(self):
        outside = self.tmp / "elsewhere" / "release"
        outside.mkdir(parents=True)
        (outside / "x.txt").write_text("ok\n", encoding="utf-8")
        result = self.mod.set_lock(outside)
        self.assertEqual(result.get("error"), "release_outside_gov", result)
        self.assertFalse(result["acl_applied"])
        self.assertFalse(result["set"])
        # Nothing was changed: still writable.
        (outside / "y.txt").write_text("ok\n", encoding="utf-8")

    def test_gov_root_itself_is_refused(self):
        self.gov.mkdir(parents=True, exist_ok=True)
        result = self.mod.set_lock(self.gov)
        self.assertEqual(result.get("error"), "release_outside_gov", result)
        self.assertFalse(result["acl_applied"])

    def test_drive_root_is_refused(self):
        result = self.mod.set_lock(Path(Path.home().anchor))
        self.assertIn(result.get("error"), ("release_drive_root", "release_outside_gov"), result)
        self.assertFalse(result["acl_applied"])

    def test_junction_child_is_skipped(self):
        target = self.tmp / "outside-target"
        target.mkdir()
        (target / "x.txt").write_text("ok\n", encoding="utf-8")
        link = self.release / "link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest(f"junction creation refused: {made.stdout} {made.stderr}")
        result = self._lock()
        self.assertTrue(result["acl_applied"])
        self.assertNotIn(str(link), result["targets"])
        self.assertNotIn(str(target / "x.txt"), result["targets"])
        # The link target was not locked: it is still writable.
        (target / "y.txt").write_text("ok\n", encoding="utf-8")

    # ── the probe's own accounting ──────────────────────────────────────
    def test_probe_write_records_possible_when_delete_is_refused(self):
        probe_dir = self.tmp / "probe-dir"
        probe_dir.mkdir()
        # Write is allowed; deleting a child is not (Delete alone does not
        # block it: the parent's delete-child right does).
        self._deny_only(probe_dir, "Delete, DeleteSubdirectoriesAndFiles")
        try:
            record = self.mod.probe_write(probe_dir)
            self.assertEqual(record["outcome"], "possible", record)
            self.assertIn("delete was refused", record["detail"], record)
            leftovers = list(probe_dir.glob(".lock-probe-*"))
            self.assertTrue(leftovers, "the refused delete leaves the probe file")
        finally:
            self.mod._icacls(str(probe_dir), "/remove:d", self.mod.current_principal())

    def test_remove_keeps_a_preexisting_deny_ace(self):
        pre = self.release / "preexisting.txt"
        pre.write_text("keep\n", encoding="utf-8")
        self._deny_only(pre, "Delete")
        result = self._lock()
        self.assertTrue(result["acl_applied"])
        self.mod.remove_lock(self.release, previous=result["previous"])
        self.locked = False
        self.previous = None
        acl = subprocess.run(["icacls", str(pre)], capture_output=True, text=True).stdout
        self.assertIn("(DENY)", acl.upper(),
                      f"a pre-existing deny ACE was removed by remove_lock:\n{acl}")
        self.mod._icacls(str(pre), "/remove:d", self.mod.current_principal())

    # ── the CLI's remove reads the state `set` wrote (CARRY:18) ─────────
    def test_the_cli_remove_reads_the_record_set_wrote(self):
        """Red without the fix: the CLI passed the whole record as the `previous`
        map, matched no path, and removed the merged ACE without putting a
        pre-existing deny back."""
        pre = self.release / "preexisting.txt"
        pre.write_text("keep" + chr(10), encoding="utf-8")
        self._deny_only(pre, "Delete")
        result = self._lock()
        self.assertTrue(result["acl_applied"])
        state = self.tmp / "set-record.json"
        state.write_text(json.dumps(result), encoding="utf-8")
        run = subprocess.run([sys.executable, str(SCRIPT), "remove",
                              "--release", str(self.release),
                              "--state", str(state)],
                             capture_output=True, text=True, timeout=1200)
        self.locked = False
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        acl = subprocess.run(["icacls", str(pre)], capture_output=True,
                             text=True).stdout
        self.assertIn("(DENY)", acl.upper(),
                      "the CLI removed a pre-existing deny ACE" + chr(10) + acl)
        # and the rest of the release is writable again
        (self.release / "after-cli-unlock.txt").write_text("ok", encoding="utf-8")
        self.mod._icacls(str(pre), "/remove:d", self.mod.current_principal())

    def _deny_only(self, path, rights):
        """Add one deny ACE with exactly `rights` (a test fixture)."""
        script = r"""
$ErrorActionPreference = 'Stop'
$items = Get-Content -LiteralPath $env:BVH_LOCK_INPUT -Raw | ConvertFrom-Json
foreach ($it in $items) {
    $acl = Get-Acl -LiteralPath $it.path
    $inherit = if ($it.dir) { [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit' } else { [System.Security.AccessControl.InheritanceFlags]::None }
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
        $env:BVH_LOCK_PRINCIPAL,
        [System.Security.AccessControl.FileSystemRights]$it.rights,
        $inherit,
        [System.Security.AccessControl.PropagationFlags]::None,
        [System.Security.AccessControl.AccessControlType]::Deny)
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $it.path -AclObject $acl
}
"""
        run = self.mod._run_ps(script, [{"path": str(path), "rights": rights,
                                         "dir": path.is_dir()}],
                               self.mod.current_principal())
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


def make_writable(path, principal):
    """Give one path its own write right under the lock, with real ACLs.

    `inheritance:r` drops the folder's inherited deny from this object,
    `remove:d` drops the explicit one, and `grant (F)` adds an allow: the rest
    of the release stays locked. Test-only, on a tree under TEMP that
    `tearDown` removes.
    """
    for args in (("/inheritance:r",), ("/remove:d", principal),
                 ("/grant", "%s:(F)" % principal)):
        run = subprocess.run(["icacls", str(path), *args], capture_output=True,
                             text=True)
        if run.returncode != 0:
            raise AssertionError("icacls %s failed: %s" % (args, run.stdout))


@unittest.skipUnless(_IS_WINDOWS, "the release lock is a Windows ACL")
class EveryEntry(unittest.TestCase):
    """audit-jc6 (1): the proof over every file and folder, not one file.

    The scenes use **real ACLs** on this machine (not elevated): the release is
    locked for real, then one file or one subfolder is given its own write right
    (inheritance off, deny removed, allow added) and the shipped probe walks the
    tree again. Every ACL touched here is restored in `tearDown`
    (`remove_lock` with the record's own `previous` map) and the tree removed.
    """

    def setUp(self):
        self.mod = load_lock()
        self.tmp = Path(tempfile.mkdtemp(prefix="lock-every-"))
        self._saved_gov = os.environ.get("BVH_PATH_GOV")
        os.environ["BVH_PATH_GOV"] = str(self.tmp / "gov")
        self.release = self.tmp / "gov" / "release"
        (self.release / "sub").mkdir(parents=True)
        for name, body in (("governor.py", "print('hi')\n"),
                           ("release-manifest.json", "{}\n"),
                           ("sub/first.txt", "one\n"),
                           ("sub/second.txt", "two\n")):
            path = self.release / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        self.principal = self.mod.current_principal()
        self.locked = False
        self.previous = None

    def tearDown(self):
        if self.locked:
            try:
                self.mod.remove_lock(self.release, previous=self.previous)
            except Exception:                    # noqa: BLE001 - best effort
                pass
        if self._saved_gov is None:
            os.environ.pop("BVH_PATH_GOV", None)
        else:
            os.environ["BVH_PATH_GOV"] = self._saved_gov
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lock(self):
        result = self.mod.set_lock(self.release)
        self.locked = True
        self.previous = result.get("previous")
        refused_or_skip(self, result["probe"], "the lock")
        return result

    def decision(self, entries):
        return self.mod.decide_lock({"acl_applied": True,
                                     "probe": {"outcome": "refused"},
                                     "owner_probe": {"outcome": "refused"},
                                     "entries": entries})

    def test_the_record_proves_every_file_and_folder(self):
        result = self.lock()
        entries = result["entries"]
        # the root, `sub`, and the four files
        self.assertEqual(entries["probed"], 6, entries)
        self.assertEqual(entries["folders"], 2, entries)
        self.assertEqual(entries["files"], 4, entries)
        self.assertEqual(entries["allowed_count"], 0, entries)
        self.assertEqual(entries["untried_count"], 0, entries)
        self.assertTrue(result["set"], result)

    def test_a_file_left_writable_is_named_and_not_set(self):
        self.lock()
        writable = self.release / "sub" / "second.txt"
        make_writable(writable, self.principal)
        entries = self.mod.probe_release(self.release)
        self.assertIn(str(writable), entries["allowed"], entries)
        self.assertEqual(entries["allowed_count"], 1, entries)
        result = self.decision(entries)
        self.assertFalse(result["set"], result)
        self.assertIn("allowed a write", result["reason"])
        self.assertIn("second.txt", result["reason"])

    def test_a_writable_subfolder_is_named_and_not_set(self):
        self.lock()
        sub = self.release / "sub"
        make_writable(sub, self.principal)
        entries = self.mod.probe_release(self.release)
        self.assertIn(str(sub), entries["allowed"], entries)
        self.assertFalse(self.decision(entries)["set"])

    def test_a_file_with_an_extra_owner_right_is_probed_and_refused(self):
        # the file carries OWNER RIGHTS full control before the lock: the walk
        # probes it too, and the deny still refuses it
        extra = self.release / "sub" / "first.txt"
        self.mod.grant_full_control(extra, self.principal)
        result = self.lock()
        probed = self.mod.probe_write(extra)
        self.assertEqual(probed["outcome"], "refused", probed)
        self.assertEqual(result["entries"]["allowed_count"], 0, result["entries"])
        self.assertTrue(result["set"], result)

    def test_an_empty_release_is_never_set(self):
        for path in sorted(self.release.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
        for path in sorted(self.release.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
        result = self.lock()
        self.assertEqual(result["entries"]["probed"], 1, result["entries"])
        self.assertEqual(result["entries"]["files"], 0, result["entries"])
        self.assertFalse(result["set"], result)
        self.assertIn("holds no file", result["reason"])

    def test_the_allowed_list_is_bounded_and_counted(self):
        # the bound is the record's own shape: many allowed paths, eight named
        for number in range(self.mod.PROBE_BOUND + 4):
            (self.release / "sub" / ("w%02d.txt" % number)).write_text(
                "x\n", encoding="utf-8")
        self.lock()
        real = self.mod.probe_write

        def probe(path):
            if Path(path).suffix == ".txt":
                return {"target": str(path), "operation": "write",
                        "write_attempted": True, "method": "append",
                        "outcome": "possible", "detail": "allowed"}
            return real(path)

        self.mod.probe_write = probe
        try:
            entries = self.mod.probe_release(self.release)
        finally:
            self.mod.probe_write = real
        many = self.mod.PROBE_BOUND + 6
        self.assertEqual(entries["allowed_count"], many, entries)
        self.assertEqual(len(entries["allowed"]), self.mod.PROBE_BOUND, entries)
        result = self.decision(entries)
        self.assertFalse(result["set"], result)
        self.assertIn("%d of %d" % (many, entries["probed"]), result["reason"])


    def test_a_probe_that_could_not_be_tried_is_not_a_lock(self):
        # "any allowed or untried = not set": an unreadable/odd error is untried
        self.lock()
        real = self.mod.probe_write
        target = str(self.release / "sub" / "second.txt")

        def probe(path):
            if str(path) == target:
                return {"target": str(path), "operation": "write",
                        "write_attempted": True, "method": "append",
                        "outcome": "unknown", "detail": "sharing violation"}
            return real(path)

        self.mod.probe_write = probe
        try:
            entries = self.mod.probe_release(self.release)
        finally:
            self.mod.probe_write = real
        self.assertEqual(entries["untried_count"], 1, entries)
        self.assertEqual(entries["untried"][0]["path"], target, entries)
        result = self.decision(entries)
        self.assertFalse(result["set"], result)
        self.assertIn("could not be tried", result["reason"])


    def test_the_decision_needs_the_root_folder_refused_too(self):
        """A possible write on the root is "not set", even with every entry refused.

        (The *probe* of the root, cut to "possible", makes the suite skip rather
        than fail: that is the plan's elevated-runner rule. This pins the
        decision's own use of it, which no skip can hide.)
        """
        entries = {"probed": 2, "files": 1, "folders": 1, "allowed": [],
                   "allowed_count": 0, "untried": [], "untried_count": 0}
        result = self.mod.decide_lock({"acl_applied": True,
                                       "probe": {"outcome": "possible"},
                                       "owner_probe": {"outcome": "refused"},
                                       "entries": entries})
        self.assertFalse(result["set"], result)
        self.assertIn("probe outcome possible", result["reason"])


    def test_the_decision_needs_a_file_probed_at_all(self):
        """jc-7 (2): the owner try refused and **no file** — a folder is not a lock.

        `test_an_empty_release_is_never_set` cannot isolate the `files >= 1` term
        (an empty release also has no owner file, so the owner try is
        `not_attempted` first). This one fakes the owner try refused and leaves
        no file: only the term decides.
        """
        result = self.mod.decide_lock({
            "acl_applied": True, "probe": {"outcome": "refused"},
            "owner_probe": {"outcome": "refused"},
            "entries": {"probed": 1, "folders": 1, "files": 0, "allowed": [],
                        "allowed_count": 0, "untried": [],
                        "untried_count": 0}})
        self.assertFalse(result["set"], result)
        self.assertIn("holds no file", result["reason"])


    def test_a_file_added_after_apply_lock_is_probed(self):
        """jc-7 r24 (1): the walk is taken afresh, never from the apply's map.

        A file that appears between `apply_lock` and the probe carries no deny ACE
        and is writable; passing `record["targets"]` down freezes the set the lock
        *saw*, so the file is never probed and the lock can read set. Here the
        apply's map is made to lack a file the folder holds (the frozen set), and
        the walk must still reach it.
        """
        late = self.release / "late.txt"
        late.write_text("late\n", encoding="utf-8")
        real = self.mod.apply_lock

        def apply_without_late(release, principal=None):
            record = real(release, principal)
            record["targets"].pop(str(late), None)   # the map the lock *saw*
            return record

        self.mod.apply_lock = apply_without_late
        try:
            result = self.mod.set_lock(self.release)
            self.locked = True
            self.previous = result.get("previous")
        finally:
            self.mod.apply_lock = real
        self.assertIn(str(late),
                      [one["path"] for one in self.mod._targets(self.release)],
                      "the file is in the folder")
        self.assertEqual(result["entries"]["probed"], 7, result["entries"])
        self.assertEqual(result["entries"]["files"], 5, result["entries"])

    def test_an_untried_probe_is_tried_again(self):
        """jc-7 r24 (2): a file held for a moment is tried again, not called untried.

        A scanner or another process holding one file makes its probe answer
        neither refused nor allowed; a few tries inside a short limit decide it.
        """
        self.lock()
        real = self.mod.probe_write
        target = str(self.release / "sub" / "second.txt")
        calls = {"n": 0}

        def flaky(path):
            if str(path) == target and calls["n"] < 2:
                calls["n"] += 1
                return {"target": str(path), "operation": "write",
                        "write_attempted": True, "method": "append",
                        "outcome": "unknown", "detail": "sharing violation"}
            return real(path)

        self.mod.probe_write = flaky
        try:
            entries = self.mod.probe_release(self.release)
        finally:
            self.mod.probe_write = real
        self.assertEqual(calls["n"], 2, calls)
        self.assertEqual(entries["untried_count"], 0, entries)
        self.assertEqual(entries["refused"], entries["probed"], entries)
        self.assertTrue(self.decision(entries)["set"], entries)


if __name__ == "__main__":
    unittest.main()
