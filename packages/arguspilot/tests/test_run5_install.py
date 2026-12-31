#!/usr/bin/env python3
"""RUN-5#1: an install cut from a branch, the record it leaves, and its own tick.

One real run of the shipped installer, into a temporary governor root, from a
branch this test makes **in a temporary clone of the tree under test** — so the
revision is this code, at this head, and the clone's refs are the test's own.
Nothing of this machine is touched: the governor's root lives under a temporary
`BVH_ROOT` and the `fake` family needs no host.

The record keeps the NAME the installer was given beside the sha (r41): the sha
is the one authority, the name is for a reader.

r42 (RUN-5#1 was only partly shown): the tick is **the installed task's own
command** — `install_release.task_definition`'s argv, verbatim, with the
release's interpreter, its entry point and its working folder, and no task
registered — and the node proves **which code ran**: the tick's own report says
the running code lies inside the release folder (`release.inside`), and with the
release's `tick.py` damaged the same command exits non-zero instead of ticking.
The release is installed with a stub interpreter (a full one makes the installer
lock and hash 2,457 more files) and then given a real one through the product's
own `copy_runtime`; the tick's report names that change and the node asserts it,
so nothing about the release is claimed pristine.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_run5_install.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import install_release  # noqa: E402

BRANCH = "integration/probe"
FAMILY = "fake"


def git(args, cwd):
    return subprocess.run(["git", "-c", "commit.gpgsign=false"] + list(args),
                          cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", timeout=300)


class IntegrationInstall(unittest.TestCase):
    """The installer from a branch of a temporary clone, its record, one tick."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run5-install-"))
        self.addCleanup(self._tidy)
        self.harness = self.tmp / "harness"
        self.root = self.harness / "gov"
        self.root.mkdir(parents=True)
        for name in ("wt", "cache", "sessions"):
            (self.harness / name).mkdir(parents=True, exist_ok=True)
        # the lock script asks `paths` for the governed tree; the release's lock
        # must be taken off in this process to prove which file runs, so the root
        # this test made is the one `paths` resolves here too
        was_root = os.environ.get("BVH_ROOT")
        os.environ["BVH_ROOT"] = str(self.harness)
        self.addCleanup(self._restore_root, was_root)
        # the code under test, at this head, in a clone of the test's own: its
        # refs are the test's, and nothing is written into the tree it tests.
        # No checkout: the installer reads the commit (git archive, ls-tree), so
        # a worktree would only be written and thrown away
        self.clone = self.tmp / "clone"
        done = git(["clone", "--quiet", "--shared", "--no-checkout",
                    str(_REPO), str(self.clone)], self.tmp)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        head = git(["rev-parse", "HEAD"], _REPO)
        self.assertEqual(head.returncode, 0, head.stderr[-600:])
        self.sha = head.stdout.strip()
        run = git(["branch", BRANCH, self.sha], self.clone)
        self.assertEqual(run.returncode, 0, run.stderr[-600:])

    @staticmethod
    def _restore_root(previous):
        if previous is None:
            os.environ.pop("BVH_ROOT", None)
        else:
            os.environ["BVH_ROOT"] = previous

    def _tidy(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def env(self):
        env = dict(os.environ)
        env.pop("PYTHONPYCACHEPREFIX", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["BVH_ROOT"] = str(self.harness)
        return env

    def install(self):
        runtime = self.tmp / "runtime"
        runtime.mkdir(exist_ok=True)
        (runtime / "python.exe").write_bytes(b"MZ")
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO / "scripts" / "install.py"),
             "--governor-release", BRANCH, "--gov-root", str(self.root),
             "--repo-root", str(self.clone), "--no-first-tick",
             "--family", FAMILY, "--runtime", str(runtime)],
            capture_output=True, text=True, encoding="utf-8", timeout=600,
            cwd=str(_REPO), env=self.env())

    def test_the_record_states_the_name_and_the_sha_it_was_cut_from(self):
        done = self.install()
        self.assertEqual(done.returncode, 0, (done.stdout[-900:],
                                              done.stderr[-900:]))
        record = json.loads(done.stdout)
        self.assertEqual(record.get("state"), "installed", record.get("state"))
        self.assertEqual(record.get("revision"), self.sha)
        self.assertEqual(record.get("revision_name"), BRANCH)
        folder = Path(record.get("folder") or "")
        manifest = json.loads((folder / "release-manifest.json").read_text(
            encoding="utf-8"))
        self.assertEqual(manifest.get("revision"), self.sha)
        self.assertEqual(manifest.get("revision_name"), BRANCH)
        self.assertTrue(str(manifest.get("source") or "").endswith("@" + self.sha),
                        manifest.get("source"))
        # LED-1 R24: the release record stands beside the store it names
        authorized = json.loads(
            (self.root / "state" / "authorized.json").read_text(
                encoding="utf-8"))
        self.assertEqual(authorized.get("revision"), self.sha)
        self.assertEqual(Path(authorized.get("store")),
                         self.root / "state" / "control.db")
        # ... and the installed task's OWN command ticks once, as its own process.
        #
        # A stub interpreter cannot start it, and installing a full interpreter
        # makes the installer lock and hash every one of its 2,457 files (measured
        # on this workstation: 198 s against 52 s for the stub). So the release
        # gets a real one from the product's own `copy_runtime`, after the pristine
        # install and with the lock taken off -- the same call the installer makes
        # -- and the tick's own release comparison then says, in the report, that
        # the folder changed. That difference is asserted, never hidden: what this
        # node proves is the command's own start (which code ran), on a release
        # whose installed record, manifest, lock and authorization are the
        # installer's.
        config = self.root / "config.json"
        self.assertTrue(config.is_file(), "the installer wrote no config")
        rows = install_release.unlock_release(str(folder),
                                              record.get("lock", {})
                                              .get("previous"))
        self.assertFalse([row for row in rows if row.get("error")], rows)
        copied = install_release.copy_runtime(sys.base_prefix, folder)
        self.assertIn("runtime/python.exe", copied["hashes"], copied["files"])
        task = install_release.task_definition(folder, config=config)
        self.assertEqual(Path(task["command"]),
                         folder / "runtime" / "python.exe")
        self.assertIn(str(folder / Path(install_release.ENTRY)), task["argv"],
                      "the command names the release's own entry point")
        self.assertEqual(Path(task["working_directory"]), folder)
        tick = self.run_task(task)
        report = self.report_of(tick)
        self.assertEqual(report.get("adapters", {}).get("family"), FAMILY,
                         report)
        # which code ran: the tick's own release comparison says the running
        # code lies INSIDE the release folder (a checkout's tick would not), and
        # it names the one file this node replaced
        release = report.get("release") or {}
        small = {key: release.get(key)
                 for key in ("ok", "inside", "revision", "counts")}
        self.assertTrue(release.get("inside"),
                        "the running code is the release's own: %r" % (small,))
        self.assertIn("runtime/python.exe", release.get("changed") or (),
                      release.get("changed"))
        self.assertFalse(release.get("ok"),
                         "the report says the release no longer matches: %r"
                         % (small,))
        self.assertEqual(report.get("env", {}).get("bytecode"), "ok",
                         report.get("env"))
        self.assertTrue(str(report["env"].get("pycache_prefix", "")).lower()
                        .startswith(str(folder).lower()), report.get("env"))
        # and the sensitive half: the release's tick.py is the file that runs.
        # Damage that one file and the same command must not tick at all
        tick_file = folder / Path(install_release.ENTRY)
        original = tick_file.read_bytes()
        try:
            tick_file.write_bytes(b"raise SystemExit(9)\n" + original)
            damaged = self.run_task(task)
        finally:
            tick_file.write_bytes(original)
        self.assertNotEqual(damaged.returncode, 0,
                            "a damaged release tick.py ticked: %s"
                            % (damaged.stdout[-400:],))
        self.assertIsNone(self.report_of(damaged), damaged.stdout[-400:])

    def run_task(self, task):
        """The task's argv, exactly, in the task's working folder -- no task."""
        return subprocess.run(task["argv"], capture_output=True, text=True,
                              encoding="utf-8", timeout=600,
                              cwd=task["working_directory"], env=self.env())

    @staticmethod
    def report_of(done):
        for stream in (done.stdout, done.stderr):
            try:
                return json.loads(stream)
            except ValueError:
                continue
        return None
