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


def _restore_env(name, previous):
    """Put one environment name back: a test's value never leaks into the next."""
    if previous is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous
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
        _was_gov = os.environ.get("BVH_PATH_GOV")
        os.environ["BVH_PATH_GOV"] = str(self.gov_root)
        self.addCleanup(_restore_env, "BVH_PATH_GOV", _was_gov)
        self.runtime = stub_runtime(self.roots.tmp)
        self.fast_lock()

    def fast_lock(self):
        # jc-7 (1): readiness probes the release again, so a record that claims
        # a lock the folder does not carry is refused — the fixture locks for
        # real, with the login that exists here (a stub cannot pass the probe).
        install.lock_release = REAL_LOCK

    def install(self, revision=None, **over):
        body = {"principal": install._lock_module().current_principal(),
                "runtime_source": self.runtime,
                "first_tick": False}
        body.update(over)
        return install.install_release(self.source.path, revision or self.rev1,
                                       str(self.gov_root), **body)


class RevisionName(Installed):
    """RUN-5 (r41): the record keeps the NAME it was given, beside the sha.

    The sha stays the one authority; the name is free words for a reader (the
    branch a release was cut from), never used to decide anything.
    """

    def test_the_branch_it_was_given_is_recorded_beside_the_sha(self):
        git(["branch", "integration/probe", self.rev2], self.source.path
            ).check_returncode()
        record = self.install(revision="integration/probe")
        self.assertEqual(record["revision"], self.rev2)
        self.assertEqual(record.get("revision_name"), "integration/probe")
        manifest = release_module.read_manifest(
            str(Path(record["folder"]) / "release-manifest.json"))
        self.assertEqual(manifest["revision"], self.rev2)
        self.assertEqual(manifest.get("revision_name"), "integration/probe")

    def test_a_sha_given_directly_is_its_own_name(self):
        record = self.install(revision=self.rev1)
        self.assertEqual(record.get("revision_name"), self.rev1)
        manifest = release_module.read_manifest(
            str(Path(record["folder"]) / "release-manifest.json"))
        self.assertEqual(manifest.get("revision_name"), self.rev1)

    def test_a_manifest_without_the_field_still_reads(self):
        """An old release keeps its manifest: the field is optional."""
        body = {"schema": release_module.SCHEMA, "revision": self.rev1,
                "installed_at": "2026-01-01T00:00:00Z", "source": "a@b",
                "files": {"core/stand_in.py": "c" * 64}}
        manifest = release_module.check_manifest(body)
        self.assertNotIn("revision_name", manifest)
        self.assertEqual(manifest["revision"], self.rev1)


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

    def test_a_lock_answer_without_a_verdict_is_not_set(self):
        """57: `applied.get("set")` missing counts as False, never True."""
        install.lock_release = REAL_LOCK

        class NoVerdict:
            @staticmethod
            def set_lock(folder, principal=None):
                return {"acl_applied": True, "detail": "", "targets": {},
                        "previous": {}}

        proof = {"write": "refused", "delete": "refused", "rename": "refused",
                 "write_detail": "", "delete_detail": "", "rename_detail": "",
                 "at": "2026-01-01T00:00:00Z", "locked": True}
        saved_module, saved_justify = install._lock_module, install.justify_lock
        install._lock_module = lambda: NoVerdict
        install.justify_lock = lambda folder, sample=None, at=None: dict(proof)
        self.addCleanup(setattr, install, "_lock_module", saved_module)
        self.addCleanup(setattr, install, "justify_lock", saved_justify)
        folder = Path(self.gov_root) / "release-a"
        folder.mkdir()
        record = install.lock_release(str(self.gov_root), str(folder), "rev-a")
        self.assertFalse(record["set"], record)
        self.assertFalse(record["locked"],
                         "a lock answer with no verdict authorized the release")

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
        """The receipt's historical name: this is the failing-report case (Y-5).

        A report of a tick that did not complete is **reported**; the one record
        that names the release, its configuration and its store is the
        installer's and is not moved back by `confirm` — the red the name
        guarded (a failed tick leaving the new release authorized) is answered
        by the shipped path, which writes no record before its tick
        (`test_store_upgrade_pointer.FailedTick`).
        """
        self.install()
        self.install(self.rev2)
        install.point(str(self.gov_root), self.rev2)
        record = self.gov_root / "state" / "authorized.json"
        before = record.read_bytes()
        bad = {"tick": 0, "release": {"revision": self.rev2, "ok": True}}
        rolled = install.confirm(str(self.gov_root), self.rev2, report=bad)
        self.assertFalse(rolled["switched"], rolled)
        self.assertFalse(rolled["rolled_back"], rolled)
        self.assertEqual(rolled["authorized"], self.rev2, rolled)
        self.assertEqual(record.read_bytes(), before,
                         "a failing report moved the record")

        good = {"tick": 4, "release": {"revision": self.rev2, "ok": True}}
        kept = install.confirm(str(self.gov_root), self.rev2, report=good)
        self.assertTrue(kept["switched"], kept)
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev2)
        self.assertEqual(record.read_bytes(), before,
                         "a passing report rewrote the record")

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


def locked_or_skip(case, lock):
    """A proven lock, or a skip only when a probe was made and was not refused.

    S3-N5: this test skipped with `(None)` because the install was refused before
    the lock (N3's up-front `--project` refusal) and the record carried no
    attempts at all — a missing record read as "this runner cannot". Nothing was
    probed there, so nothing is known: that is a failure, never a skip. A skip
    says one thing only: the three probes ran and this runner let one through
    (an elevated context), so the lock cannot be proven here.
    """
    case.assertIsInstance(lock, dict,
                          "the install carries no lock record: %r" % (lock,))
    attempts = lock.get("attempts")
    case.assertIsInstance(attempts, dict,
                          "the lock record carries no attempts: %r" % (lock,))
    case.assertEqual(sorted(attempts), ["delete", "rename", "write"], attempts)
    if lock.get("locked"):
        case.assertEqual(set(attempts.values()), {"refused"},
                         "a locked release with an attempt that was not refused: %r"
                         % (lock,))
        return
    case.assertTrue([one for one in attempts.values() if one != "refused"],
                    "the lock is not proven although every attempt was refused: %r"
                    % (lock,))
    case.skipTest("this runner does not refuse the denied operations (%s)"
                  % (attempts,))


class Entry(Installed):
    """The shipped flag, with the REAL lock, and what it wrote (and refused)."""

    def test_the_shipped_flag_with_the_real_lock(self):
        """Red when the flag authorizes on an unproven lock, or exits 0 on a tick
        that did not complete. The ACL pass is real here (a small release).

        The shipped path names the project: the `kimi-code` family's first tick is
        built from it (CFG-1), and without it the installer refuses before the
        copy and never reaches the lock — the record then has no attempts at all,
        which is a failure and not a skip (S3-N5).
        """
        install.lock_release = REAL_LOCK
        project = Path(self.roots.tmp) / "project.json"
        project.write_text(json.dumps(gov_kit.PROJECT), encoding="utf-8")
        run = subprocess.run(
            [sys.executable, "-X", "utf8",
             str(gov_kit.REPO / "scripts" / "install.py"),
             "--governor-release", self.rev1, "--gov-root", str(self.gov_root),
             "--repo-root", str(self.source.path),
             "--runtime", self.runtime,
             "--project", str(project)],
            cwd=str(Path(self.roots.tmp)), capture_output=True, text=True,
            timeout=900)
        body = json.loads(run.stdout)
        locked_or_skip(self, body.get("lock"))
        self.assertEqual(set(body["lock"]["attempts"].values()), {"refused"},
                         body["lock"]["attempts"])
        # the stub interpreter cannot start: the first tick fails (P4)
        self.assertEqual(run.returncode, 4, run.stdout[-500:] + run.stderr[-300:])
        self.assertEqual(body["state"], "rolled_back", body.get("state"))
        self.assertIsNone(install.authorized(str(self.gov_root)))
        self.assertTrue((self.gov_root / "releases" / self.rev1).is_dir(),
                        "the release folder stays")

    def test_a_lock_record_with_no_attempt_is_not_a_skip(self):
        """The rule itself: no probe made is a failure; a probe let through is a skip."""
        with self.assertRaises(AssertionError):
            locked_or_skip(self, {"locked": False, "attempts": None})
        with self.assertRaises(AssertionError):
            locked_or_skip(self, None)
        with self.assertRaises(unittest.SkipTest):
            locked_or_skip(self, {"locked": False,
                                  "attempts": {"write": "possible",
                                               "delete": "possible",
                                               "rename": "possible"}})

    def test_the_release_is_locked_against_write_delete_and_rename(self):
        """Red when the lock is claimed and a write, a delete or a rename lands."""
        install.lock_release = REAL_LOCK
        record = self.install(principal=None)
        locked_or_skip(self, record.get("lock"))
        self.addCleanup(install.unlock_release, record["folder"],
                        record["lock"]["previous"])
        target = Path(record["folder"]) / "core" / "stand_in.py"
        with self.assertRaises(PermissionError):
            target.write_text("tampered" + chr(10), encoding="utf-8")
        with self.assertRaises(PermissionError):
            target.unlink()
        with self.assertRaises(PermissionError):
            os.replace(str(target), str(target.with_name("renamed.py")))


class Upgrade(Installed):
    """Point 5: one verb; a release already in force is a repeat that runs nothing."""

    def test_the_verb_points_and_a_repeat_runs_nothing(self):
        """Red when `install_release` points without running the first tick, or
        repeats a release already in force (K-4c).

        The second install here is the fixture's `--no-first-tick` (the shipped
        path always ticks first); the third names the same release and store, so
        nothing is run or written. "A tick that does not complete writes
        nothing" is held at the shipped path by
        `test_store_upgrade_pointer.FailedTick`.
        """
        self.install()
        self.install(self.rev2)
        record = self.install(self.rev2, first_tick=True, family="fake")
        self.assertEqual(record["state"], "installed", record)
        self.assertIs(record.get("repeat"), True, record)
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev2)


class Extra(Installed):
    """P3: a file added while locking is not authorized, and the extras are named."""

    def test_a_file_added_while_locking_is_refused(self):
        """Red when compare_manifest ignores extra files: a file dropped into the
        release while it is locked would be authorized and then run."""
        stub = install.lock_release

        def add(root, folder, revision, principal=None, at=None):
            (Path(folder) / "core" / "json.py").write_text("foreign" + chr(10),
                                                           encoding="utf-8")
            return stub(root, folder, revision, principal=principal, at=at)

        install.lock_release = add
        self.addCleanup(setattr, install, "lock_release", stub)
        with self.assertRaises(install.InstallRefused) as caught:
            self.install()
        self.assertIn("extra", str(caught.exception))
        self.assertIn("core/json.py", str(caught.exception))
        self.assertIsNone(install.authorized(str(self.gov_root)))

    def add_extra(self, folder, revision):
        """Put a file into the release that its manifest never saw, and lock on.

        jc-7 (1): the folder really is locked, so the file is added the way a
        writer with ACL rights would manage it — the lock is taken off, the file
        written, and the lock applied again; the manifest still does not name
        it, which is what readiness, point and confirm must say.
        """
        module = install._lock_module()
        state = install.lock_state(str(self.gov_root), revision) or {}
        module.remove_lock(str(folder), previous=state.get("previous"))
        (Path(folder) / "core" / "json.py").write_text("foreign" + chr(10),
                                                       encoding="utf-8")
        module.set_lock(str(folder))

    def test_readiness_and_confirm_name_an_extra_file(self):
        """Red when only the after-lock compare looks: an extra file the folder
        gains later must make readiness, point and confirm refuse too."""
        record = self.install()
        self.add_extra(record["folder"], self.rev1)
        state = install.readiness(str(self.gov_root), self.rev1)
        self.assertFalse(state["ready"])
        self.assertTrue(any("no manifest names" in why for why in state["why"]),
                        state["why"])
        second = self.install(self.rev2)
        install.point(str(self.gov_root), self.rev2)
        # the extra file is added to the release the switch would confirm
        self.add_extra(second["folder"], self.rev2)
        rolled = install.confirm(str(self.gov_root), self.rev2,
                                 report={"tick": 1,
                                         "release": {"revision": self.rev2,
                                                     "ok": True}})
        self.assertFalse(rolled["switched"], rolled)
        self.assertIn("no manifest names", rolled["why"])
        with self.assertRaises(install.InstallRefused):
            install.point(str(self.gov_root), self.rev2)


class NeverLocked(Installed):
    """P1 and P2: point asks readiness, and a kill before the lock is repeatable."""

    def unlock(self):
        """A lock that is not proven (nothing is written beside the release)."""
        return lambda root, folder, revision, principal=None, at=None: {
            "folder": str(folder), "revision": revision, "acl_applied": False,
            "locked": False, "targets": 0, "previous": {},
            "attempts": {"write": "possible", "delete": "possible",
                         "rename": "possible"}}

    def test_point_refuses_a_release_that_was_never_locked(self):
        """Red when point only looks for the folder: an unlocked release would be
        authorized and started."""
        install.lock_release = self.unlock()
        record = self.install()
        self.assertEqual(record["state"], "installed_unlocked", record)
        with self.assertRaises(install.InstallRefused) as caught:
            install.point(str(self.gov_root), self.rev1)
        self.assertIn("lock", str(caught.exception))
        self.assertIsNone(install.authorized(str(self.gov_root)))

    def test_a_kill_between_rename_and_lock_is_repeated_at_the_lock(self):
        """Red when a folder with the right content but no lock is called "foreign
        or changed": the install could never be repeated."""
        stub = install.lock_release

        def die(root, folder, revision, principal=None, at=None):
            raise KeyboardInterrupt("killed between the rename and the lock")

        install.lock_release = die
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.install()
        finally:
            install.lock_release = stub
        folder = self.gov_root / "releases" / self.rev1
        self.assertTrue(folder.is_dir(), "the rename happened before the kill")
        record = self.install()
        self.assertEqual(record.get("resumed_at"), "lock", record)
        self.assertTrue(record["lock"]["locked"], record["lock"])
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev1)

    def test_kills_before_the_rename_leave_a_partial_that_is_finished(self):
        """Red when a file the release writes lands after the rename: a kill
        before it would leave a folder no repeat could finish.

        The configuration is not one of them any more (LED-1 R24): it is written
        for the release after its tick, so only the manifest has to land first.
        """
        for where, revision in (("_write_manifest", self.rev3),):
            real = getattr(install, where)

            def die(*args, **kwargs):
                raise KeyboardInterrupt("killed at " + where)

            setattr(install, where, die)
            try:
                with self.assertRaises(KeyboardInterrupt):
                    self.install(revision)
            finally:
                setattr(install, where, real)
            final = self.gov_root / "releases" / revision
            self.assertFalse(final.is_dir(),
                             "the rename came before %s" % (where,))
            record = self.install(revision)
            self.assertIn(record["state"], ("installed", "pointed", "upgraded"),
                          record)
            self.assertTrue((self.gov_root / "releases" / revision).is_dir())


class LockRecord(Installed):
    """S3-N5 r12: a boolean is not a proof; every authorizer reads the three attempts.

    `readiness` (and the seam's `previous`, and the install itself) must demand
    `write`, `delete` and `rename`, each `refused`; a record that is JSON but not
    an object is refused by name (`schema_refused`), never an AttributeError. An
    install whose record carries no attempts is told the way out: run the
    installer again for that revision, which repeats at the lock step.
    """

    def ready(self):
        return install.readiness(str(self.gov_root), self.rev1)

    def store(self, record, revision=None):
        install.store_lock_state(str(self.gov_root), revision or self.rev1,
                                 record)
        return record

    def test_a_locked_flag_without_the_attempts_is_not_proven(self):
        """Red when `locked: true` alone is trusted: the record proves nothing."""
        self.install()
        self.store({"locked": True, "acl_applied": True, "attempts": None})
        state = self.ready()
        self.assertFalse(state["ready"], state)
        refused = [why for why in state["why"] if why.startswith("lock:")]
        self.assertTrue(refused, state["why"])
        self.assertIn("not proven", refused[0])
        self.assertIn("installer", refused[0],
                      "the way out is not named: %r" % (refused[0],))

    def test_a_record_with_no_attempts_key_is_not_proven(self):
        self.install()
        self.store({"locked": True, "acl_applied": True})
        state = self.ready()
        self.assertFalse(state["ready"], state)
        self.assertTrue([why for why in state["why"]
                         if why.startswith("lock: not proven")], state["why"])

    def test_an_attempt_that_was_not_refused_is_not_proven(self):
        self.install()
        self.store({"locked": True, "acl_applied": True,
                    "attempts": {"write": "refused", "delete": "refused",
                                 "rename": "possible"}})
        state = self.ready()
        self.assertFalse(state["ready"], state)
        self.assertTrue([why for why in state["why"]
                         if why.startswith("lock: not proven")], state["why"])

    def test_an_attempt_that_is_missing_by_name_is_not_proven(self):
        self.install()
        self.store({"locked": True, "acl_applied": True,
                    "attempts": {"write": "refused", "delete": "refused"}})
        self.assertFalse(self.ready()["ready"])

    def test_a_record_that_is_not_an_object_is_refused_by_name(self):
        """Red when a JSON list reaches `.get`: an AttributeError, not a refusal."""
        self.install()
        path = install.store_lock_state(str(self.gov_root), self.rev1, [1, 2])
        with self.assertRaises(install.InstallRefused) as caught:
            install.readiness(str(self.gov_root), self.rev1)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED,
                         caught.exception)
        self.assertIn("not an object", str(caught.exception))
        self.assertIn(str(path), str(caught.exception))

    def test_an_unproven_previous_is_not_a_confirmed_previous(self):
        self.install()
        self.store({"locked": True, "acl_applied": True, "attempts": None})
        self.assertIsNone(install._confirmed_previous(str(self.gov_root),
                                                      self.rev1))

    def test_an_in_memory_record_that_is_not_proven_authorizes_nothing(self):
        """Red when the install authorizes on `locked` before it proves it."""
        stub = install.lock_release

        def half(root, folder, revision, principal=None, at=None):
            record = {"folder": str(folder), "revision": revision,
                      "acl_applied": True, "locked": True, "targets": 3,
                      "previous": {},
                      "attempts": {"write": "refused", "delete": "refused",
                                   "rename": "possible"}}
            install.store_lock_state(root, revision, record)
            return record

        install.lock_release = half
        self.addCleanup(setattr, install, "lock_release", stub)
        record = self.install()
        self.assertEqual(record["state"], "installed_unlocked", record)
        self.assertIsNone(install.authorized(str(self.gov_root)))

    def test_the_way_out_is_the_installer_again(self):
        """An existing install whose record carries no attempts: re-run it."""
        self.install()
        self.store({"locked": True, "acl_applied": True, "attempts": None})
        self.assertFalse(self.ready()["ready"])
        record = self.install()
        self.assertEqual(record.get("resumed_at"), "lock", record)
        self.assertEqual(sorted(record["lock"]["attempts"]),
                         ["delete", "rename", "write"], record["lock"])
        self.assertEqual(set(record["lock"]["attempts"].values()), {"refused"})
        self.assertEqual(install.authorized(str(self.gov_root)), self.rev1)


class FirstTick(Installed):
    """P4: the first install runs its first tick, and a failed one authorizes nothing."""

    def test_a_first_install_whose_tick_fails_authorizes_nothing(self):
        """Red when the first install skips its tick: an interpreter that cannot
        start would still leave a release authorized and exit 0."""
        record = self.install(first_tick=True, family="fake")
        self.assertEqual(record["state"], "rolled_back", record)
        self.assertEqual(record["exit_code"], 4)
        self.assertFalse(record["first_tick"]["completed"])
        self.assertIsNone(install.authorized(str(self.gov_root)))
        self.assertTrue(Path(record["folder"]).is_dir(), "the folder stays")
        self.assertTrue((Path(record["folder"]) / "release-manifest.json").is_file())


class Report(Installed):
    """P5: a report of the wrong shape is one refusal; a broken switch is refused."""

    def test_a_report_of_the_wrong_shape_is_refused(self):
        """Red when a list, a bool or a number reads as a completed tick."""
        self.install()
        self.install(self.rev2)
        install.point(str(self.gov_root), self.rev2)
        cases = {
            "a list": [1],
            "a release that is a list": {"tick": 1, "release": [1]},
            "a tick that is a bool": {"tick": True,
                                      "release": {"revision": self.rev2,
                                                  "ok": True}},
            "an ok that is a number": {"tick": 3,
                                       "release": {"revision": self.rev2,
                                                   "ok": 1}},
        }
        for label, bad in cases.items():
            with self.assertRaises(install.InstallRefused, msg=label) as caught:
                install.confirm(str(self.gov_root), self.rev2, report=bad)
            self.assertTrue(caught.exception.code, label)

    def test_a_broken_switch_is_refused_by_its_name(self):
        """Red when a switch.json that cannot be read counts as "no switch"."""
        self.install()
        self.install(self.rev2)
        install.point(str(self.gov_root), self.rev2)
        switch = self.gov_root / "switch.json"
        good = switch.read_bytes()
        for bad in (b"", b"[1]", b'{"revision": 5}'):
            switch.write_bytes(bad)
            with self.assertRaises(install.InstallRefused, msg=repr(bad)) as caught:
                install.confirm(str(self.gov_root), self.rev2, report={})
            self.assertIn("switch.json", str(caught.exception), repr(bad))
        switch.write_bytes(good)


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
        _was_gov = os.environ.get("BVH_PATH_GOV")
        os.environ["BVH_PATH_GOV"] = str(root)
        self.addCleanup(_restore_env, "BVH_PATH_GOV", _was_gov)
        head = git(["rev-parse", "HEAD"], gov_kit.REPO).stdout.decode().strip()
        record = install.install_release(str(gov_kit.REPO), head, str(root),
                                         first_tick=False, family="fake")
        self.assertEqual(record["state"], "installed", record)
        definition = record["task"]
        foreign = Path(self.roots.tmp) / "elsewhere"
        foreign.mkdir()
        run = subprocess.run(definition["argv"], cwd=str(foreign),
                             capture_output=True, text=True, timeout=900,
                             env=gov_kit.child_env())
        self.assertEqual(run.returncode, 0, run.stdout[-800:] + run.stderr[-800:])
        body = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertGreater(body["tick"], 0)
        self.assertEqual(body["release"]["revision"], head)
        # every file the manifest names was read and none differs, and the
        # entry's own folder lies inside the release root: the release reads
        # `ok` and `inside` true (S7a-B2 R1 and R2, `lanes/s1/S7a-B2-seam.md`)
        self.assertEqual(body["release"]["counts"]["failed"], 0, body["release"])
        self.assertTrue(body["release"]["inside"], body["release"])
        self.assertTrue(body["release"]["ok"], body["release"])
        self.assertEqual(body["release"]["counts"]["read"],
                         body["release"]["counts"]["found"], body["release"])
        self.assertEqual(body["release"]["changed"], [], body["release"])
        self.assertTrue((root / "snapshot.json").is_file() or
                        (root / "state" / "snapshot.json").is_file(),
                        "no board was published")
        self.assertIsNone(definition["environment"].get("PYTHONPYCACHEPREFIX"))
        self.assertTrue(definition["bytecode_off"])


def grant_back(path, principal):
    """Give one file its write right back after the lock (test-only, real ACLs)."""
    for args in (("/inheritance:r",), ("/remove:d", principal),
                 ("/grant", "%s:(F)" % principal)):
        run = subprocess.run(["icacls", str(path), *args], capture_output=True,
                             text=True)
        if run.returncode != 0:
            raise AssertionError("icacls %s failed: %s" % (args, run.stdout))


class Reprobe(Installed):
    """jc-7 (1): readiness probes the lock again; the record is history."""

    def setUp(self):
        super().setUp()
        install.lock_release = REAL_LOCK

    def test_a_right_given_back_after_the_lock_is_not_ready(self):
        """Red when readiness believes the record: a re-granted file is never seen.

        The manifest hashes contents, so an ACL grant leaves it matching; only a
        probe of the release finds the write right that came back.
        """
        record = self.install(principal=install._lock_module().current_principal())
        self.assertEqual(record["state"], "installed", record)
        state = install.readiness(str(self.gov_root), self.rev1)
        self.assertTrue(state["ready"], state["why"])
        target = Path(record["folder"]) / "core" / "stand_in.py"
        grant_back(target, record["lock"]["principal"])
        self.addCleanup(
            subprocess.run, ["icacls", str(target), "/remove:d",
                             record["lock"]["principal"]],
            capture_output=True, text=True)
        with open(target, "a", encoding="utf-8") as handle:
            handle.write("")           # the right really is back
        state = install.readiness(str(self.gov_root), self.rev1)
        self.assertFalse(state["ready"], "a re-granted file read as ready")
        self.assertTrue(any("stand_in.py" in why for why in state["why"]),
                        state["why"])


    def test_an_untried_entry_is_not_called_a_returned_right(self):
        """jc-7 r24 (2): a file held for a moment says "not proven", not "came back".

        The start must tell the two apart: an allowed write is the owner's word
        given back (the governor stays down); an untried probe is a file that
        another process held (also not ready, with its own words).
        """
        record = self.install()
        real = install._lock_module()

        class Held:
            def probe_lock(self, release, targets=None):
                probed = real.probe_lock(release, targets)
                probed["entries"] = dict(probed["entries"],
                                         allowed=[], allowed_count=0,
                                         untried=[{"path": str(Path(release) / "core" / "stand_in.py"),
                                                   "outcome": "unknown"}],
                                         untried_count=1)
                return probed

            decide_lock = staticmethod(real.decide_lock)

        install._lock_module = lambda: Held()
        self.addCleanup(setattr, install, "_lock_module", lambda: real)
        state = install.readiness(str(self.gov_root), self.rev1)
        self.assertFalse(state["ready"], state["why"])
        joined = " ".join(state["why"])
        self.assertIn("could not be tried", joined)
        self.assertIn("time(s)", joined)        # the tries it made are said
        self.assertNotIn("write right came back", joined)


if __name__ == "__main__":
    unittest.main()
