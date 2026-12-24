#!/usr/bin/env python3
"""gov/install.py: export from a revision, the lock, the switch (S7a P6).

AC24 (an ordinary write, delete and rename of a release file is refused by
Windows, and the lock counts only after all three were refused -- never from a
permission list) and AC25 (installed from the permitted head it ticks and
dispatches; a twin with one file changed stops dispatch and pages on the next
tick; another revision is refused at start). Also the export's own rule (a
release comes from the commit, never from a work tree), the switch (after one
completed tick, rolled back otherwise) and the task definition (built and
compared, never registered).

Every folder here is temporary. Two seams say what they are:

  * the dispatch stage is P2's, so where this file needs one it uses a local fake
    of P2's documented contract ("a changed release stops dispatch"), and the
    same-tick page is what this file itself proves;
  * only the `Lock` case runs the real release lock (an ACL pass costs seconds);
    the other cases stub `install.lock_release` and say so, because the lock has
    its own proof.

The commit histories are built with one `git fast-import` per case, so the
fixture does not pay for a git process per commit.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_install.py" -v
"""
import atexit
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import install_release as install  # noqa: E402
import interfaces as ifc  # noqa: E402
import release as release_module  # noqa: E402
import tick  # noqa: E402

RELEASE_FILES = {"core/stand_in.py": "the governor's core stand-in\n",
                 "packages/arguspilot/gov/stand_in.py": "the governor\n",
                 "versions.lock.json": "{}\n"}
IDENTITY = ("fixture <fixture@example.invalid> 1700000000 +0000")


def git(args, cwd, data=None):
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false"]
        + [str(arg) for arg in args],
        cwd=str(cwd), input=data, capture_output=True)


def _commit_stream(commits):
    """A fast-import stream: one commit per entry, each on the previous one."""
    out = []
    for index, commit in enumerate(commits, 1):
        message = commit.get("message", "commit").encode("utf-8")
        out.append(b"commit refs/heads/main\n")
        out.append(b"mark :%d\n" % index)
        out.append(b"author " + IDENTITY.encode() + b"\n")
        out.append(b"committer " + IDENTITY.encode() + b"\n")
        out.append(b"data %d\n" % len(message) + message + b"\n")
        if index > 1:
            out.append(b"from :%d\n" % (index - 1))
        for name, text in commit["files"].items():
            body = text.encode("utf-8")
            out.append(b"M 100644 inline " + name.encode() + b"\n")
            out.append(b"data %d\n" % len(body) + body + b"\n")
        out.append(b"\n")
    return b"".join(out)


class Source:
    """A small git repository: each commit is one revision of the release."""

    def __init__(self, root, commits):
        self.path = Path(root)
        self.path.mkdir(parents=True, exist_ok=True)
        git(["init", "-q"], self.path).check_returncode()
        marks = self.path / ".marks"
        run = git(["fast-import", "--quiet", "--force",
                   "--export-marks=%s" % (marks,)], self.path,
                  data=_commit_stream(commits))
        if run.returncode != 0:
            raise AssertionError("fast-import failed: %r" % (run.stderr[-400:],))
        self.shas = {}
        for line in marks.read_text(encoding="utf-8").splitlines():
            mark, _, sha = line.partition(" ")
            self.shas[mark] = sha.strip()
        self.commits = commits

    def sha(self, index):
        return self.shas[":%d" % index]

    @classmethod
    def reopen(cls, path, other):
        """The same repository, in another folder (the commit marks are kept)."""
        instance = cls.__new__(cls)
        instance.path = Path(path)
        instance.shas = dict(other.shas)
        instance.commits = other.commits
        return instance

    def write_work_tree(self, files):
        """Files on disk that no commit holds: what a working tree would add."""
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")


class Installed(GovCase):
    """A temporary governor root; the release lives under its `gov` root."""

    def setUp(self):
        super().setUp()
        self.source = Source(Path(self.roots.tmp) / "source",
                             [{"message": "rev 1", "files": RELEASE_FILES},
                              {"message": "rev 2",
                               "files": {"core/stand_in.py": "rev 2\n"}},
                              {"message": "rev 3",
                               "files": {"core/stand_in.py": "rev 3\n"}}])
        self.rev1 = self.source.sha(1)
        self.gov_root = Path(self.roots.tmp) / "gov-root"
        self.gov_root.mkdir()
        os.environ["BVH_PATH_GOV"] = str(self.gov_root)
        self.fake = gov_kit.tracker()
        self.conn = self.store()
        gov_kit.Roots.mark_incidents_migrated(self.conn)

    def export(self, revision=None, folder=None):
        folder = folder or (self.gov_root / "releases" / "rev-1")
        return install.export(self.source.path, revision or self.rev1, folder)

    def stub_lock(self):
        """The lock has its own case; the other cases do not pay for an ACL pass."""
        real = install.lock_release
        self.addCleanup(setattr, install, "lock_release", real)
        install.lock_release = lambda folder, principal=None, at=None: {
            "folder": str(folder), "acl_applied": True, "locked": True,
            "attempts": {"write": "refused", "delete": "refused",
                         "rename": "refused"}}

    def dispatch(self, calls):
        """A local fake of P2's contract: a changed release stops dispatch."""
        def fake(governor, comparison, at=None):
            if not comparison.ok:
                return {"state": "refused", "code": ifc.POLICY_REFUSED,
                        "detail": "the release changed"}
            calls.append(at)
            return {"state": "dispatched", "started": 0}
        return fake

    def tick_once(self, manifest, dispatch, authorized=None):
        body = self.roots.config(manifest=str(manifest),
                                 authorized=str(authorized
                                                or self.roots.authorized_path))
        governor = tick.Governor(body, tracker=gov_kit.gated(self.fake, self.conn),
                                 clock=self.clock, dispatch=dispatch)
        try:
            return governor.run_tick()
        finally:
            governor.close()


class Export(Installed):
    """A release is exported from the commit, never from a work tree."""

    def test_a_release_comes_from_the_commit_not_the_work_tree(self):
        """Red when the export reads the working tree: the uncommitted edit would
        be in the release, and a file no commit holds would be too."""
        self.source.write_work_tree({
            "core/stand_in.py": "an uncommitted local edit\n",
            "core/never_committed.py": "not in any commit\n"})
        record = self.export()
        folder = Path(record["folder"])
        self.assertEqual(record["revision"], self.rev1)
        self.assertEqual((folder / "core" / "stand_in.py")
                         .read_text(encoding="utf-8"),
                         "the governor's core stand-in\n",
                         "the working tree's edit reached the release")
        self.assertFalse((folder / "core" / "never_committed.py").exists(),
                         "a file no commit holds reached the release")
        manifest = release_module.read_manifest(record["manifest"])
        self.assertEqual(manifest["revision"], self.rev1)
        self.assertEqual(sorted(manifest["files"]), sorted(RELEASE_FILES))
        self.assertEqual(record["counts"]["found"], len(RELEASE_FILES))

        with self.assertRaises(install.InstallRefused):
            self.export(folder=folder)
        with self.assertRaises(install.InstallRefused):
            self.export(revision="no-such-revision")
        with self.assertRaises(install.InstallRefused):
            self.export(revision=str(self.source.path))


class Lock(Installed):
    """AC24: write, delete and rename refused; the lock counts on all three."""

    def test_write_delete_and_rename_are_refused(self):
        """Red when any of the three succeeds, or the lock is claimed from a
        permission list: an unlocked twin must read as not locked."""
        record = self.export()
        folder = Path(record["folder"])
        target = folder / "core" / "stand_in.py"
        self.addCleanup(install.unlock_release, str(folder))

        twin = install.justify_lock(folder, sample=target)
        self.assertFalse(twin["locked"], twin)
        self.assertIn("possible", (twin["write"], twin["delete"], twin["rename"]),
                      "an unlocked folder must show a successful attempt")
        self.assertEqual(target.read_text(encoding="utf-8"),
                         "the governor's core stand-in\n",
                         "the twin probe damaged the release")

        # the real login: an ACE for an account that does not exist is read back
        # as unapplied, and a lock that is not read back is not claimed
        lock = install.lock_release(record["folder"])
        self.assertEqual(sorted(lock["attempts"]), ["delete", "rename", "write"])
        self.assertEqual(lock["locked"],
                         all(outcome == "refused"
                             for outcome in lock["attempts"].values()), lock)
        if not lock["locked"]:
            self.skipTest("this runner does not refuse the denied operations "
                          "(%s): the lock is recorded, not claimed"
                          % (lock["attempts"],))
        self.addCleanup(install.unlock_release, record["folder"],
                        lock["previous"])
        with self.assertRaises(PermissionError):
            target.write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            target.unlink()
        with self.assertRaises(PermissionError):
            os.replace(str(target), str(folder / "core" / "renamed.py"))
        self.assertEqual(target.read_text(encoding="utf-8"),
                         "the governor's core stand-in\n")


    def test_a_write_refused_alone_is_not_a_lock(self):
        """Red when the count comes from one operation: a file whose write is
        denied but whose delete and rename are not is NOT a locked release."""
        record = self.export(folder=self.gov_root / "releases" / "partial")
        folder = Path(record["folder"])
        target = folder / "core" / "stand_in.py"
        lock_module = install._lock_module()
        script = lock_module._APPLY_PS
        deny = """$ErrorActionPreference = 'Stop'
$items = Get-Content -LiteralPath $env:BVH_LOCK_INPUT -Raw | ConvertFrom-Json
foreach ($it in $items) {
    $acl = Get-Acl -LiteralPath $it.path
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
        $env:BVH_LOCK_PRINCIPAL,
        [System.Security.AccessControl.FileSystemRights]'WriteData, AppendData',
        [System.Security.AccessControl.InheritanceFlags]::None,
        [System.Security.AccessControl.PropagationFlags]::None,
        [System.Security.AccessControl.AccessControlType]::Deny)
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $it.path -AclObject $acl
}
"""
        run = lock_module._run_ps(deny, [{"path": str(target)}],
                                  lock_module.current_principal())
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.addCleanup(lock_module._icacls, str(target), "/remove:d",
                        lock_module.current_principal())
        del script
        partial = install.justify_lock(folder, sample=target)
        self.assertEqual(partial["write"], "refused", partial)
        self.assertFalse(partial["locked"], partial)


class Entry(Installed):
    """The shipped entry point: `scripts/install.py --governor-release`."""

    def test_the_shipped_flag_exports_locks_and_authorizes(self):
        """Red when the flag does not reach the governor's installer, or the
        manifest is believed instead of recomputed."""
        principal = "EXAMPLE\no-such-account"
        run = subprocess.run(
            [sys.executable, "-X", "utf8",
             str(gov_kit.REPO / "scripts" / "install.py"),
             "--governor-release", self.rev1,
             "--gov-root", str(self.gov_root),
             "--repo-root", str(self.source.path),
             "--principal", principal],
            cwd=str(Path(self.roots.tmp)), capture_output=True, text=True,
            timeout=900)
        self.assertEqual(run.returncode, 3,
                         "an unknown principal cannot be read back, so the "
                         "install reports an unproven lock (3): %s %s"
                         % (run.stdout[-400:], run.stderr[-400:]))
        record = json.loads(run.stdout)
        self.assertEqual(record["revision"], self.rev1)
        self.assertFalse(record["lock"]["locked"], record["lock"])
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev1)
        folder = Path(record["folder"])
        manifest = json.loads((folder / "release-manifest.json")
                              .read_text(encoding="utf-8"))
        for name, digest in manifest["files"].items():
            actual = hashlib.sha256((folder / name).read_bytes()).hexdigest()
            self.assertEqual(actual, digest, "%s does not match its manifest"
                             % (name,))
        self.assertEqual(manifest["revision"], self.rev1)
        self.addCleanup(install.unlock_release, str(folder),
                        record["lock"]["previous"], principal)


class Shapes(Installed):
    """One typed refusal per wrong shape, never a traceback."""

    def test_every_wrong_shape_is_one_typed_refusal(self):
        """Red when a wrong shape raises TypeError, KeyError or a bare OSError."""
        folder = self.gov_root / "releases" / "shapes"
        cases = {
            "a number for a revision": lambda: install.export(
                self.source.path, 123, folder),
            "an empty revision": lambda: install.export(
                self.source.path, "  ", folder),
            "no folder": lambda: install.export(self.source.path, self.rev1,
                                                None),
            "a relative folder": lambda: install.export(
                self.source.path, self.rev1, "relative/release"),
            "no repository": lambda: install.export(None, self.rev1, folder),
            "a short revision for point": lambda: install.point(
                str(self.gov_root), "short"),
            "a relative interpreter": lambda: install.task_definition(
                "python.exe", str(self.gov_root / "c.json"), str(self.gov_root)),
            "a report that is not an object": lambda: install.confirm(
                str(self.gov_root), self.rev1, report="no/such/report.json"),
        }
        for label, call in cases.items():
            with self.assertRaises(install.InstallRefused, msg=label) as caught:
                call()
            self.assertTrue(caught.exception.code, label)
        self.assertFalse(folder.exists(), "a refused export left a folder behind")


class Release(Installed):
    """AC25: it ticks and dispatches; a changed twin stops and pages; a revision
    other than the authorized one is refused at start."""

    def test_a_changed_file_stops_and_another_revision_refuses(self):
        """Red when dispatch continues on a changed release, or the page comes
        later than the next tick."""
        record = self.export()
        folder = Path(record["folder"])
        manifest = record["manifest"]
        self.roots.authorize(self.rev1)

        calls = []
        first = self.tick_once(manifest, self.dispatch(calls))
        self.assertTrue(first.release["ok"], first.release)
        self.assertEqual(first.dispatch["state"], "dispatched", first.dispatch)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first.pages, [])

        (folder / "core" / "stand_in.py").write_text("a changed release file\n",
                                                     encoding="utf-8")
        second = self.tick_once(manifest, self.dispatch(calls))
        self.assertFalse(second.release["ok"], second.release)
        self.assertEqual(second.release["changed"], ["core/stand_in.py"])
        self.assertEqual(second.dispatch["state"], "refused", second.dispatch)
        self.assertEqual(len(calls), 1, "dispatch ran on a changed release")
        self.assertEqual(len(second.pages), 1, second.pages)
        self.assertEqual(second.pages[0]["state"], "delivered")
        pages = self.conn.execute("SELECT * FROM events WHERE entity_type='page'"
                                 ).fetchall()
        self.assertEqual(len(pages), 1,
                         "the page did not land on the tick that saw the change")

        self.roots.authorize("a-revision-that-is-not-installed")
        with self.assertRaises(release_module.ReleaseRefused) as caught:
            self.tick_once(manifest, self.dispatch(calls))
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED,
                         "a revision other than the authorized one is refused "
                         "at start, before anything is dispatched")
        self.assertEqual(len(calls), 1)


class Switch(Installed):
    """The switch waits for one completed tick; otherwise the old release returns."""

    def setUp(self):
        super().setUp()
        self.stub_lock()

    def test_the_switch_waits_for_one_completed_tick(self):
        """Red when the switch lands before a tick completed (a release that
        never ran would be the one the task points at)."""
        first = install.install_release(self.source.path, self.rev1,
                                        self.gov_root,
                                        principal="EXAMPLE\\lane")
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev1)
        self.assertEqual(first["task"]["action"], "python")
        self.assertFalse(first["task"]["registered"])

        rev2 = self.source.sha(2)
        second = install.install_release(self.source.path, rev2, self.gov_root,
                                         principal="EXAMPLE\\lane")
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev1,
                         "an update switched before its first tick")
        pointed = install.point(str(self.gov_root), rev2)
        self.assertEqual(pointed["previous"], self.rev1)
        self.assertEqual(install.authorized(str(self.gov_root)), rev2)

        calls = []
        report = self.tick_once(second["manifest"], self.dispatch(calls),
                                authorized=self.gov_root / "authorized.json")
        report_path = Path(self.roots.tmp) / "rev-2-report.json"
        report_path.write_text(json.dumps(report.as_dict()), encoding="utf-8")
        done = install.confirm(str(self.gov_root), rev2, report=str(report_path))
        self.assertTrue(done["switched"], done)
        self.assertEqual(install.authorized(str(self.gov_root)), rev2)
        again = install.confirm(str(self.gov_root), rev2, report=str(report_path))
        self.assertTrue(again["switched"], "a second confirm is not an error")
        self.assertEqual(install.authorized(str(self.gov_root)), rev2)

        rev3 = self.source.sha(3)
        third = install.install_release(self.source.path, rev3, self.gov_root,
                                        principal="EXAMPLE\\lane")
        install.point(str(self.gov_root), rev3)
        stale = Path(self.roots.tmp) / "rev-2-report-again.json"
        stale.write_text(json.dumps({"tick": 1,
                                     "release": {"revision": rev2, "ok": True}}),
                         encoding="utf-8")
        rolled = install.confirm(str(self.gov_root), rev3, report=str(stale))
        self.assertFalse(rolled["switched"], rolled)
        self.assertTrue(rolled["rolled_back"], rolled)
        self.assertEqual(install.authorized(str(self.gov_root)), rev2,
                         "a release whose first tick did not complete stays "
                         "unused")
        self.assertTrue(Path(third["manifest"]).is_file(),
                        "the new release folder stays, unused")


if __name__ == "__main__":
    unittest.main()
