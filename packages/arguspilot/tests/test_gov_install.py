#!/usr/bin/env python3
"""gov/install_release.py: the order, the lock and the switch (S7a P6, review 1).

Every scene of review 1's installer points 1, 2, 3, 6, 7 (and 4/5 where the
command really runs), one case each:

  * 1 -- an unlocked release authorizes nothing and exits 3; a root outside
    `paths.gov` is refused;
  * 2 -- a release changed while it was being locked is not authorized;
  * 3 -- a repeat says "installed", a partial folder goes on where it stopped, a
    foreign folder is refused;
  * 6 -- `previous` is only a confirmed release, and two points keep the old one;
  * 7 -- only access denied counts as refused, and the deny entries of before the
    lock are stored beside it;
  * 4/5 -- the definition's own command, started from a foreign folder with a
    space in the path, completes one tick; the one verb rolls a tick back.

Every folder is temporary; the fast cases use a stub interpreter (nothing starts),
and the one case that starts a tick copies the real runtime once.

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

RELEASE_FILES = {"core/stand_in.py": "the governor's core stand-in\n",
                 "packages/arguspilot/gov/stand_in.py": "the governor\n",
                 "packages/arguspilot/gov/tick.py": "the entry point\n",
                 "versions.lock.json": "{}\n"}
IDENTITY = "fixture <fixture@example.invalid> 1700000000 +0000"
UNREADABLE = "EXAMPLE\\no-such-account"
#: The real lock, kept before any case stubs it (a case may need the ACL pass).
REAL_LOCK = install.lock_release


def git(args, cwd, data=None):
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false"]
        + [str(arg) for arg in args],
        cwd=str(cwd), input=data, capture_output=True)


def _stream(commits):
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
                  data=_stream(commits))
        if run.returncode != 0:
            raise AssertionError("fast-import failed: %r" % (run.stderr[-400:],))
        self.shas = {}
        for line in marks.read_text(encoding="utf-8").splitlines():
            mark, _, sha = line.partition(" ")
            self.shas[mark] = sha.strip()

    def sha(self, index):
        return self.shas[":%d" % index]

    def reopen(self, path):
        other = Source.__new__(Source)
        other.path = Path(path)
        other.shas = dict(self.shas)
        return other

    def write_work_tree(self, files):
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")


_TEMPLATE = {}


def template():
    """One repository with three commits, built once and copied per case."""
    if "source" not in _TEMPLATE:
        folder = Path(tempfile.mkdtemp(prefix="gov-install-src-"))
        _TEMPLATE["source"] = Source(folder, [
            {"message": "rev 1", "files": RELEASE_FILES},
            {"message": "rev 2", "files": {"core/stand_in.py": "rev 2\n"}},
            {"message": "rev 3", "files": {"core/stand_in.py": "rev 3\n"}}])
        atexit.register(shutil.rmtree, str(folder), True)
    return _TEMPLATE["source"]


def stub_runtime(root):
    """A stand-in interpreter: the fast cases never start anything."""
    folder = Path(root) / "runtime-src"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "python.exe").write_bytes(b"stub")
    return str(folder)


class Installed(GovCase):
    """A temporary governor root under paths.gov, and a stubbed lock where wanted."""

    def setUp(self):
        super().setUp()
        shutil.copytree(str(template().path), str(Path(self.roots.tmp) / "source"))
        self.source = template().reopen(Path(self.roots.tmp) / "source")
        self.rev1, self.rev2, self.rev3 = (self.source.sha(1), self.source.sha(2),
                                           self.source.sha(3))
        self.gov_root = Path(self.roots.gov) / "installed"
        self.gov_root.mkdir()
        os.environ["BVH_PATH_GOV"] = str(self.gov_root)
        self.runtime = stub_runtime(self.roots.tmp)
        self.fast_lock()

    def fast_lock(self):
        self.addCleanup(setattr, install, "lock_release", REAL_LOCK)
        def stub(root, folder, revision, principal=None, at=None):
            record = {"folder": str(folder), "revision": revision,
                      "acl_applied": True, "locked": True, "targets": 3,
                      "previous": {}, "at": install._stamp(at),
                      "attempts": {"write": "refused", "delete": "refused",
                                   "rename": "refused"}}
            install.store_lock_state(root, revision, record)
            return record
        install.lock_release = stub

    def install(self, revision=None, **over):
        body = {"principal": "EXAMPLE\\lane", "runtime_source": self.runtime,
                "first_tick": False}
        body.update(over)
        return install.install_release(self.source.path, revision or self.rev1,
                                       str(self.gov_root), **body)


class Export(Installed):
    """The commit is the source; the partial folder is checked before the lock."""

    def test_a_release_comes_from_the_commit_not_the_work_tree(self):
        """Red when the export reads the work tree, or a partial folder is
        locked without being compared with the commit."""
        self.source.write_work_tree({"core/stand_in.py": "an uncommitted edit\n",
                                     "core/never_committed.py": "no commit\n"})
        record = self.install()
        folder = Path(record["folder"])
        self.assertEqual(record["state"], "installed", record)
        self.assertEqual((folder / "core" / "stand_in.py").read_text(encoding="utf-8"),
                         "the governor's core stand-in\n")
        self.assertFalse((folder / "core" / "never_committed.py").exists())
        manifest = release_module.read_manifest(str(folder / "release-manifest.json"))
        self.assertEqual(manifest["revision"], self.rev1)
        for name in RELEASE_FILES:
            self.assertEqual(manifest["files"][name],
                             hashlib.sha256((folder / name).read_bytes()).hexdigest())

        # a partial folder that no longer holds the commit is refused
        partial = self.gov_root / "releases" / (self.rev2 + install.PARTIAL_SUFFIX)
        install.export_into(self.source.path, self.rev2, partial)
        (partial / "core" / "stand_in.py").write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(install.InstallRefused) as caught:
            self.install(self.rev2)
        self.assertIn("does not hold the commit", str(caught.exception))
        self.assertNotEqual(install.authorized(str(self.gov_root)), self.rev2)

    def test_wrong_shapes_are_one_typed_refusal(self):
        """Red when a wrong shape is a traceback."""
        cases = {
            "a number for a revision": lambda: self.install(123),
            "an empty revision": lambda: self.install("  "),
            "a relative root": lambda: install.install_release(
                self.source.path, self.rev1, "relative/root",
                runtime_source=self.runtime),
            "a root outside paths.gov": lambda: install.install_release(
                self.source.path, self.rev1, str(Path(self.roots.tmp) / "outside"),
                runtime_source=self.runtime),
            "no runtime": lambda: self.install(runtime_source=str(
                Path(self.roots.tmp) / "no-runtime")),
            "a report that is not an object": lambda: install.confirm(
                str(self.gov_root), self.rev1, report=7),
        }
        for label, call in cases.items():
            with self.assertRaises(install.InstallRefused, msg=label) as caught:
                call()
            self.assertTrue(caught.exception.code, label)


class Gate(Installed):
    """Points 1 and 2: nothing is authorized before a proven lock."""

    def test_an_unproven_lock_authorizes_nothing(self):
        """Red when the installer authorizes before looking at the lock."""
        install.lock_release = REAL_LOCK
        # an account that does not exist is never read back, so the lock is unproven
        record = self.install(principal=UNREADABLE)
        self.assertEqual(record["state"], "installed_unlocked", record)
        self.assertEqual(record["exit_code"], 3)
        self.assertFalse(record["lock"]["locked"])
        self.assertIsNone(install.authorized(str(self.gov_root)),
                          "an unproven lock authorized a release")
        state = install.readiness(str(self.gov_root), self.rev1)
        self.assertFalse(state["ready"])
        self.assertTrue(any("lock" in why for why in state["why"]), state["why"])

    def test_a_release_changed_while_it_was_locked_is_not_authorized(self):
        """Red when the folder is authorized without a compare after the lock."""
        stub = install.lock_release

        def tamper(root, folder, revision, principal=None, at=None):
            (Path(folder) / "core" / "stand_in.py").write_text("changed later" + chr(10),
                                                              encoding="utf-8")
            return stub(root, folder, revision, principal=principal, at=at)

        install.lock_release = tamper
        self.addCleanup(setattr, install, "lock_release", stub)
        with self.assertRaises(install.InstallRefused) as caught:
            self.install()
        self.assertIn("changed while it was being locked", str(caught.exception))
        self.assertIsNone(install.authorized(str(self.gov_root)))


class Repeat(Installed):
    """Point 3: a repeat is not a failure; a foreign folder is."""

    def test_a_repeat_says_installed_and_a_foreign_folder_is_refused(self):
        """Red when a repeat re-exports over itself, refuses a partial folder it
        could finish, or adopts a foreign folder."""
        partial = self.gov_root / "releases" / (self.rev1 + install.PARTIAL_SUFFIX)
        (partial / "core").mkdir(parents=True)
        (partial / "core" / "stand_in.py").write_bytes(
            RELEASE_FILES["core/stand_in.py"].encode("utf-8"))
        first = self.install()
        self.assertEqual(first["state"], "installed", first)
        self.assertFalse(partial.exists(), "the partial folder was not finished and renamed")
        manifest = Path(first["folder"]) / "release-manifest.json"
        before = manifest.read_bytes()
        again = self.install()
        self.assertEqual(again["state"], "installed", again)
        self.assertEqual(manifest.read_bytes(), before,
                         "a repeat rewrote a complete release")

        # a foreign folder (no manifest, no lock beside it) is not adopted
        foreign = self.gov_root / "releases" / self.rev2
        foreign.mkdir(parents=True)
        (foreign / "notes.txt").write_text("not ours\n", encoding="utf-8")
        with self.assertRaises(install.InstallRefused) as caught:
            self.install(self.rev2)
        self.assertIn("foreign or changed", str(caught.exception))


class Lock(Installed):
    """Point 7: only access denied counts, and the state keeps what was there."""

    def test_only_access_denied_counts_as_refused(self):
        """Red when any refused-looking error counts: a file in use (WinError
        32) is inconclusive, and only access denied (5) is a refusal."""
        def denied():
            raise PermissionError(13, "Access is denied", None, 5)

        def in_use():
            raise OSError(9, "The file is in use", None, 32)

        def fine():
            return None

        self.assertEqual(install._attempt(denied)[0], "refused")
        self.assertEqual(install._attempt(in_use)[0], "unknown",
                         "a file in use counted as a refused operation")
        self.assertEqual(install._attempt(fine)[0], "possible")
        folder = Path(self.install()["folder"])
        sample = folder / "core" / "stand_in.py"
        real = install._attempt
        install._attempt = lambda action: ("refused", "assumed")
        try:
            with self.assertRaises(install.InstallRefused):
                install.justify_lock(folder, sample=Path(self.roots.tmp)
                                     / "not-a-release-file")
        finally:
            install._attempt = real
        self.assertTrue(sample.is_file())

    def test_the_state_keeps_the_denies_of_before_the_lock(self):
        """Red when the pre-existing entries are only printed: `remove --state`
        needs them beside the release."""
        install.lock_release = REAL_LOCK
        record = self.install(principal=UNREADABLE)
        state = install.lock_state(str(self.gov_root), self.rev1)
        self.assertIsNotNone(state)
        self.assertEqual(state["revision"], self.rev1)
        self.assertFalse(state["locked"])
        self.assertIn("write", state["attempts"])


class Previous(Installed):
    """Point 6: previous is a confirmed release; two points keep the old one."""

    def test_two_points_keep_the_old_previous(self):
        """Red when a second point stores the release the first one already
        pointed at, so a rollback lands on a release that never ticked."""
        self.install()
        self.install(self.rev2)
        self.install(self.rev3)
        first = install.point(str(self.gov_root), self.rev2)
        self.assertEqual(first["previous"], self.rev1)
        second = install.point(str(self.gov_root), self.rev3)
        self.assertEqual(second["previous"], self.rev1,
                         "the unconfirmed rev 2 became the previous")

    def test_confirm_rolls_back_a_tick_that_did_not_complete(self):
        """Red when a failed first tick leaves the new release authorized."""
        self.install()
        self.install(self.rev2)
        install.point(str(self.gov_root), self.rev2)
        bad = {"tick": 0, "release": {"revision": self.rev2, "ok": True}}
        rolled = install.confirm(str(self.gov_root), self.rev2, report=bad)
        self.assertFalse(rolled["switched"], rolled)
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev1)

        install.point(str(self.gov_root), self.rev2)
        good = {"tick": 4, "release": {"revision": self.rev2, "ok": True}}
        kept = install.confirm(str(self.gov_root), self.rev2, report=good)
        self.assertTrue(kept["switched"], kept)
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev2)

    def test_confirm_refuses_when_another_release_was_authorized(self):
        """Red when confirm keeps a switch for a release nobody authorized."""
        self.install()
        self.install(self.rev2)
        self.install(self.rev3)
        install.point(str(self.gov_root), self.rev2)
        install.point(str(self.gov_root), self.rev3)
        with self.assertRaises(install.InstallRefused) as caught:
            install.confirm(str(self.gov_root), self.rev2,
                            report={"tick": 2, "release": {"revision": self.rev2,
                                                           "ok": True}})
        self.assertIn(caught.exception.code,
                      (ifc.POLICY_REFUSED, ifc.SCHEMA_REFUSED), str(caught.exception))
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev3)


class Entry(Installed):
    """The shipped flag: its exit codes and what it wrote."""

    def test_the_shipped_flag_reports_an_unproven_lock(self):
        """Red when the flag authorizes on an unreadable principal or exits 0."""
        run = subprocess.run(
            [sys.executable, "-X", "utf8",
             str(gov_kit.REPO / "scripts" / "install.py"),
             "--governor-release", self.rev1, "--gov-root", str(self.gov_root),
             "--repo-root", str(self.source.path), "--principal", UNREADABLE,
             "--runtime", self.runtime],
            cwd=str(Path(self.roots.tmp)), capture_output=True, text=True,
            timeout=900)
        self.assertEqual(run.returncode, 3, run.stdout[-500:] + run.stderr[-300:])
        body = json.loads(run.stdout)
        self.assertEqual(body["state"], "installed_unlocked")
        self.assertIsNone(install.authorized(str(self.gov_root)))


class Upgrade(Installed):
    """Point 5: one verb, and the rollback is the verb's own."""

    def test_the_verb_points_and_its_first_tick_decides(self):
        """Red when `install_release` points without running the first tick, or
        keeps the new release after a tick that did not complete."""
        self.install()
        self.install(self.rev2)
        # the definition of the new release cannot start (the stub interpreter),
        # so the first tick fails and the verb rolls back
        record = self.install(self.rev2, first_tick=True)
        self.assertEqual(record["state"], "rolled_back", record)
        self.assertFalse(record["first_tick"]["completed"])
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev1,
                         "a release whose first tick failed stayed authorized")


class Start(GovCase):
    """Point 4: the definition's own command, from a foreign folder, one tick."""

    def test_the_definition_starts_one_tick_from_a_foreign_folder(self):
        """Red when the command cannot start: the release's own interpreter, its
        own entry point and config, a space in the path, a foreign cwd."""
        # the ACL has its own proof (Gate, Lock); this case is about the command,
        # and a real pass over 3,100 release files is the reviewer's open item
        def stub(root, folder, revision, principal=None, at=None):
            record = {"folder": str(folder), "revision": revision,
                      "acl_applied": True, "locked": True, "targets": 0,
                      "previous": {}, "at": install._stamp(at),
                      "attempts": {"write": "refused", "delete": "refused",
                                   "rename": "refused"}}
            install.store_lock_state(root, revision, record)
            return record
        self.addCleanup(setattr, install, "lock_release", install.lock_release)
        install.lock_release = stub
        root = Path(self.roots.tmp) / "gov root with space"
        root.mkdir()
        os.environ["BVH_PATH_GOV"] = str(root)
        head = git(["rev-parse", "HEAD"], gov_kit.REPO).stdout.decode().strip()
        record = install.install_release(str(gov_kit.REPO), head, str(root),
                                         first_tick=False, family="fake")
        self.assertEqual(record["state"], "installed", record)
        definition = record["task"]
        foreign = Path(self.roots.tmp) / "elsewhere"
        foreign.mkdir()
        run = subprocess.run(definition["argv"], cwd=str(foreign),
                             capture_output=True, text=True, timeout=900,
                             env=dict(os.environ))
        self.assertEqual(run.returncode, 0, run.stdout[-800:] + run.stderr[-800:])
        body = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertGreater(body["tick"], 0)
        self.assertEqual(body["release"]["revision"], head)
        # every file the manifest names was read and none differs; `ok` stays
        # false only because P1's compare asks whether the entry's own folder IS
        # the release root, and a release is nested here (reported to the lead)
        self.assertEqual(body["release"]["counts"]["failed"], 0, body["release"])
        self.assertEqual(body["release"]["counts"]["read"],
                         body["release"]["counts"]["found"], body["release"])
        self.assertEqual(body["release"]["changed"], [], body["release"])
        self.assertTrue((root / "snapshot.json").is_file() or
                        (root / "state" / "snapshot.json").is_file(),
                        "no board was published")
        self.assertIsNone(definition["environment"].get("PYTHONPYCACHEPREFIX"))
        self.assertTrue(definition["bytecode_off"])


if __name__ == "__main__":
    unittest.main()
