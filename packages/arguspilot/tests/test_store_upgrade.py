#!/usr/bin/env python3
"""LED-2#2: a new release over an older store (plan lines 130 and 664).

A release of a later schema refuses a store of an earlier one, and until now it
refused for ever: `open_control` answers `upgrade_required` and the install stops
there. The clause under test, through the shipped installer and the real tick of
the release being installed:

  1. the old release's **prepare** — here its equivalent, because no shipped
     release has a prepare to run: a byte-identical copy of the old store and its
     hash, handed to `core/backup.py::change_schema` as the record it wants
     (what is lost is the record's own provenance: backup id, event count, chain
     head, and the integrity read the new code cannot make inside an older store);
  2. the **copy migrated**; the store in force is untouched while the release is
     unproven;
  3. the **first tick of the new release on the copy** — through
     `config.upgrade.json`, the owner's configuration with `db` on the copy;
  4. the **switch only on a completed tick** — the same decision that ends the
     release's standing switch replaces the store with one `os.replace`.

A tick that does not complete rolls the store back and deletes the copy: the old
store was never written, so it is identical, not restored. A kill before the
replace and a kill after it (before the record was written) each leave one
readable store and a release that matches it; the next run of the shipped
command converges without doing anything twice.

Two fixture notes, both named where the assertions rely on them:

* **one sha.** The old and the new release are the same code here; the store's
  version is the only thing that differs. The release-pair mechanics (point,
  authorize, standing switch) have their own cases in `test_gov_install.py`.
* **a five-file runtime.** `copy_runtime` copies what the runtime source holds;
  this fixture's holds the interpreter and its DLLs, and the standard library is
  read from the interpreter that built this one (`PYTHONHOME`), which keeps the
  release small enough to lock in seconds. A shipped release carries `Lib` and
  `DLLs` too.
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
_REPO = _HERE.parents[2]
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gov_kit  # noqa: E402
import state_schema  # noqa: E402

GOV = _REPO / "packages" / "arguspilot" / "gov"
INSTALLER = GOV / "install_release.py"
RUNTIME_NAMES = ("python.exe", "pythonw.exe", "python3.dll", "python310.dll",
                 "python311.dll", "python312.dll", "vcruntime140.dll",
                 "vcruntime140_1.dll")


def git(args, cwd):
    tool = gov_kit.real_git()
    run = subprocess.run([tool] + list(args), cwd=str(cwd), capture_output=True,
                         text=True, timeout=300, env=gov_kit._git_env(tool))
    if run.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(args),
                                                    run.stderr[-400:]))
    return run.stdout


def release_files():
    """The files a release of this package needs: its modules and its entry."""
    names = []
    for pattern in ("core/*.py", "packages/*.py", "packages/arguspilot/**/*",
                    "scripts/lock_release.py"):
        for path in sorted(_REPO.glob(pattern)):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if "tests" in path.parts:
                continue
            names.append(path.relative_to(_REPO))
    return names


def build_source(folder):
    """One commit holding the release: a temporary repository inside the test."""
    folder.mkdir(parents=True, exist_ok=True)
    git(["init", "-q", "-b", "main"], folder)
    for name in release_files():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(_REPO / name), str(target))
    # the `fake` family imports its two doubles by their top-level names; a
    # fixture release carries them beside the modules that import them
    shutil.copyfile(str(_REPO / "core" / "tests" / "adapter_doubles.py"),
                    str(folder / "core" / "adapter_doubles.py"))
    shutil.copyfile(str(_REPO / "packages" / "arguspilot" / "tests" / "fake_host.py"),
                    str(folder / "packages" / "arguspilot" / "fake_host.py"))
    git(["add", "-A"], folder)
    git(["-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture",
         "commit", "-q", "-m", "the release"], folder)
    return git(["rev-parse", "HEAD"], folder).strip()


def fixture_runtime(folder):
    """The interpreter files a release copies, without the standard library."""
    folder = folder / "runtime-source"
    folder.mkdir(parents=True, exist_ok=True)
    base = Path(sys.base_prefix)
    for name in RUNTIME_NAMES:
        origin = base / name
        if origin.is_file():
            shutil.copyfile(str(origin), str(folder / name))
    if not (folder / "python.exe").is_file():
        raise unittest.SkipTest("this interpreter has no python.exe to copy")
    return folder


def reset_acl(folder):
    """Take the release lock off a fixture tree so it can be removed."""
    if os.name != "nt" or not Path(folder).is_dir():
        return
    subprocess.run(["icacls", str(folder), "/reset", "/T", "/C", "/Q"],
                   capture_output=True, text=True)


def remove(folder):
    reset_acl(folder)

    def force(action, path, _exc):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        action(path)

    shutil.rmtree(str(folder), onerror=force)


def digest(path):
    import hashlib
    body = hashlib.sha256()
    with open(str(path), "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            body.update(block)
    return body.hexdigest()


def cli(env, *args):
    """The shipped installer, as a command: its record or its refusal, by exit."""
    run = subprocess.run([sys.executable, str(INSTALLER)] + list(args), env=env,
                         capture_output=True, text=True, timeout=900)
    body = None
    for chunk in ((run.stdout or "").strip(),):
        try:
            body = json.loads(chunk)
        except ValueError:
            body = None
    if body is None:
        for line in reversed((run.stdout or "").splitlines()):
            if line.strip().startswith("{"):
                try:
                    body = json.loads(line)
                except ValueError:
                    body = None
                break
    return run, body


class Prepared(unittest.TestCase):
    """A release installed once; each case gives it a state root of its own.

    The release is built and locked in `setUpClass` (an export plus a lock is the
    slow part of an install), and every case runs the shipped command against
    that release with `--state-root` naming a fresh folder holding an older
    store — so each case exercises the upgrade path and nothing else.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="gov-upgrade-"))
        cls.source = cls.tmp / "source"
        cls.sha = build_source(cls.source)
        cls.runtime = fixture_runtime(cls.tmp)
        cls.gov = cls.tmp / "gov"
        cls.gov.mkdir(parents=True)
        cls.state = cls.tmp / "state"
        run, body = cli(cls.environment(cls.gov), *cls.argv(
            cls.source, cls.sha, cls.gov, cls.runtime, cls.state), "--no-first-tick")
        if run.returncode != 0 or not body:
            raise unittest.SkipTest(
                "the fixture release could not be installed here: %s"
                % ((run.stdout or "")[-400:] + (run.stderr or "")[-800:],))
        cls.built = body

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "tmp", None) is not None:
            remove(cls.tmp)

    @staticmethod
    def environment(gov):
        env = dict(os.environ)
        env["BVH_PATH_GOV"] = str(gov)
        env["PYTHONHOME"] = str(sys.base_prefix)
        for name in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX",
                     "PYTHONPATH"):
            env.pop(name, None)
        return env

    @staticmethod
    def argv(source, sha, gov, runtime, state):
        return ("--governor-release", sha, "--gov-root", str(gov),
                "--repo-root", str(source), "--runtime", str(runtime),
                "--state-root", str(state), "--family", "fake")

    def setUp(self):
        self.case = Path(tempfile.mkdtemp(prefix="gov-upgrade-case-"))
        self.addCleanup(shutil.rmtree, str(self.case), True)
        self.state = self.case / "state"
        self.state.mkdir(parents=True)
        self.env = self.environment(type(self).gov)
        self.store = self.state / "control.db"
        # a case starts where the class's install left the root: no switch and no
        # upgrade configuration owed by an earlier case
        for name in ("store-switch.json", "config.upgrade.json"):
            try:
                (type(self).gov / name).unlink()
            except FileNotFoundError:
                pass

    # -- the fixtures ----------------------------------------------------
    def old_store(self, version=1):
        """Put a store of an earlier schema where the configuration will name it."""
        source = self.case / "older.db"
        conn = state_schema.open_control(
            str(source), create=True,
            migrations=state_schema.CONTROL_MIGRATIONS[:version])
        conn.close()
        self.assertEqual(state_schema.version_of(source), version)
        shutil.copyfile(str(source), str(self.store))
        self.assertEqual(state_schema.version_of(self.store), version)
        return self.store

    def installed_store(self):
        """A store this release made: what `--no-first-tick` left in the class."""
        self.assertEqual(state_schema.version_of(type(self).state / "control.db"),
                         state_schema.CONTROL_VERSION)
        shutil.copyfile(str(type(self).state / "control.db"), str(self.store))
        return self.store

    def install(self, *extra):
        return cli(self.env, *self.argv(type(self).source, type(self).sha,
                                       type(self).gov, type(self).runtime,
                                       self.state), *extra)

    def hold_the_mutex(self):
        """A governor already holds this state root: the tick cannot start."""
        import tick as tick_module
        lock = tick_module.GovernorLock(str(self.state))
        self.assertTrue(lock.acquire(), "the fixture could not take the mutex")
        self.addCleanup(lock.release)
        return lock

    def leftovers(self):
        """The copies beside the store: the backup a switch keeps, or a copy."""
        sidecars = (self.store.name, self.store.name + "-shm",
                    self.store.name + "-wal")
        return sorted(p.name for p in self.state.glob("*.db*")
                      if p.name not in sidecars)


class CarriedAcross(Prepared):
    """The store of an earlier schema, carried across by the release's own tick."""

    def test_the_older_store_is_migrated_and_switched_after_a_completed_tick(self):
        self.old_store()
        before = digest(self.store)
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertEqual(body.get("state"), "upgraded", body)
        # the store the configuration names is the migrated one, and the tick
        # that ran it completed on the new revision
        self.assertEqual(state_schema.version_of(self.store),
                         state_schema.CONTROL_VERSION)
        self.assertTrue(body["first_tick"]["completed"], body["first_tick"])
        self.assertEqual(body["first_tick"]["report"]["release"]["revision"],
                         type(self).sha)
        # the tick read the copy, not the store in force: the copy was a file
        # `change_schema` made beside it and the record names it
        self.assertEqual(body["store"]["from"], 1)
        self.assertEqual(body["store"]["to"], state_schema.CONTROL_VERSION)
        # the copy the tick read is gone (it is the store now) and the record says
        # so; the upgrade configuration went with it
        self.assertFalse((type(self).gov / "config.upgrade.json").exists())
        switch = json.loads((type(self).gov / "store-switch.json")
                            .read_text("utf-8"))
        self.assertIs(switch["switched"], True)
        self.assertEqual(switch["from_version"], 1)
        self.assertEqual(switch["to_version"], state_schema.CONTROL_VERSION)
        self.assertFalse(Path(switch["to"]).exists())
        self.assertEqual(self.leftovers(), ["control.db.pre-1"])
        # nothing was written to the old file: the copy beside it holds the bytes
        # it had before the run, so every row the store now holds came from the
        # tick that read the migrated copy
        backup = self.store.with_name("control.db.pre-1")
        self.assertEqual(digest(backup), before)
        self.assertNotEqual(digest(self.store), before)

    def test_a_tick_that_does_not_complete_leaves_the_old_store_in_force(self):
        self.old_store()
        before = digest(self.store)
        self.hold_the_mutex()
        run, body = self.install()
        self.assertEqual(run.returncode, 4, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertEqual(body.get("state"), "rolled_back", body)
        self.assertFalse(body["first_tick"]["completed"], body["first_tick"])
        self.assertEqual(digest(self.store), before)
        self.assertEqual(state_schema.version_of(self.store), 1)
        self.assertEqual(self.leftovers(), [])
        self.assertFalse((type(self).gov / "store-switch.json").exists())
        self.assertFalse((type(self).gov / "config.upgrade.json").exists())


class Killed(Prepared):
    """One readable store and a matching release after a kill at each step."""

    def test_a_kill_before_the_switch_converges_on_the_next_run(self):
        self.old_store()
        before = digest(self.store)
        import store_upgrade
        plan = store_upgrade.prepare(type(self).gov, self.store,
                                     revision=type(self).sha)
        self.assertIsNotNone(plan, "an older store is a plan, not nothing")
        self.assertFalse(plan["switched"])
        # the state a kill after prepare leaves — and after the tick of a run that
        # never reached the decision, since the tick writes the copy, not the
        # store in force: the copy migrated, the store untouched, the record
        self.assertEqual(state_schema.version_of(plan["copy"]),
                         state_schema.CONTROL_VERSION)
        self.assertEqual(digest(self.store), before)
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        self.assertEqual(state_schema.version_of(self.store),
                         state_schema.CONTROL_VERSION)
        self.assertEqual(digest(self.store.with_name("control.db.pre-1")), before)
        self.assertEqual(self.leftovers(), ["control.db.pre-1"],
                         "the second run made no second copy")
        self.assertIs(json.loads((type(self).gov / "store-switch.json")
                                 .read_text("utf-8"))["switched"], True)

    def test_a_kill_inside_the_switch_converges_on_the_next_run(self):
        self.old_store()
        before = digest(self.store)
        import store_upgrade
        plan = store_upgrade.prepare(type(self).gov, self.store,
                                     revision=type(self).sha)
        # exactly what the switch does, and nothing after it: the replace landed,
        # the record was not written
        os.replace(str(plan["copy"]), str(self.store))
        self.assertEqual(state_schema.version_of(self.store),
                         state_schema.CONTROL_VERSION)
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        self.assertEqual(state_schema.version_of(self.store),
                         state_schema.CONTROL_VERSION)
        switch = json.loads((type(self).gov / "store-switch.json")
                            .read_text("utf-8"))
        self.assertIs(switch["switched"], True)
        self.assertEqual(digest(self.store.with_name("control.db.pre-1")), before)
        self.assertEqual(self.leftovers(), ["control.db.pre-1"])


class Held(Prepared):
    """A store that cannot be read is named, and nothing is moved."""

    def test_an_unreadable_store_is_held_and_named(self):
        self.installed_store()
        self.store.write_bytes(b"not a store at all\n")
        before = digest(self.store)
        run, body = self.install()
        self.assertEqual(run.returncode, 2, (run.stdout or "")[-800:])
        self.assertEqual(body.get("code"), "store_unreadable", body)
        self.assertEqual(digest(self.store), before)
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
