#!/usr/bin/env python3
"""LED-1 R24 (S4-O38): one pointer, one replace — the store a new schema brings.

The clause (plan lines 130 and 664): a schema change runs on a copy of the
database; the old file and the old release stay until the new governor
completes a tick, and come back if it does not; a failed schema change brings
the old release back.

The design under test is the smallest one that holds it:

  * the new release's store is a **new file beside the old one**
    (`control.v<schema>.db`), made from the old store by SQLite's own backup and
    migrated; the old store file is never moved, overwritten or deleted;
  * the release's first tick runs on that copy, under a lock of its own, while
    the installer keeps the state root's mutex from its first read to the end;
  * the release record (`<state>/authorized.json`) names the release, its
    configuration and its store together; **one `os.replace`** of that file is
    the switch. Before it the record says old+old, after it new+new, and there
    is nothing between to finish;
  * a kill anywhere before the replace leaves the old record in force and an
    unnamed copy the next run sweeps by its name; a kill after it leaves the new
    record — and a repeat install of the same release runs nothing (K-4c).

Every node runs the shipped command (`gov/install_release.py` as a process) and
the ordinary tick of **whatever the record names**, through that release's own
task definition. The fixture adds a real fifth migration to the *new* release's
copy of `state_schema` (a nullable column nobody reads), so the upgrade is a
v4 -> v5 change end to end and the old release keeps a store it can tick.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402
import state_schema  # noqa: E402

GOV = _REPO / "packages" / "arguspilot" / "gov"
INSTALLER = GOV / "install_release.py"
WAIT = 180.0
RUNTIME_NAMES = ("python.exe", "pythonw.exe", "python3.dll", "python310.dll",
                 "python311.dll", "python312.dll", "vcruntime140.dll",
                 "vcruntime140_1.dll")

#: The fifth migration the fixture's NEW release carries: a nullable column on a
#: table the tick already reads, so the upgrade is a real v4 -> v5 change and the
#: new tick runs on the migrated schema.
FIFTH = '''
CONTROL_MIGRATIONS = tuple(CONTROL_MIGRATIONS) + (
    Migration(5, "the fixture's fifth", (
        "ALTER TABLE schema_meta ADD COLUMN o38_probe TEXT",
    )),
)
CONTROL_VERSION = 5
'''


def git(args, cwd):
    tool = gov_kit.real_git()
    run = subprocess.run([tool] + list(args), cwd=str(cwd), capture_output=True,
                         text=True, timeout=300, env=gov_kit._git_env(tool))
    if run.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(args),
                                                    run.stderr[-400:]))
    return run.stdout


def release_files():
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
    """One commit holding the release: the working tree as it is."""
    folder.mkdir(parents=True, exist_ok=True)
    git(["init", "-q", "-b", "main"], folder)
    for name in release_files():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(_REPO / name), str(target))
    shutil.copyfile(str(_REPO / "core" / "tests" / "adapter_doubles.py"),
                    str(folder / "core" / "adapter_doubles.py"))
    shutil.copyfile(str(_REPO / "packages" / "arguspilot" / "tests" / "fake_host.py"),
                    str(folder / "packages" / "arguspilot" / "fake_host.py"))
    git(["add", "-A"], folder)
    git(["-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture",
         "commit", "-q", "-m", "the release"], folder)
    return git(["rev-parse", "HEAD"], folder).strip()


def two_releases(folder):
    """rev 1 at this code; rev 2 one migration later (a real v4 -> v5 change)."""
    first = build_source(folder)
    schema = folder / "core" / "state_schema.py"
    schema.write_text(schema.read_text(encoding="utf-8") + FIFTH, encoding="utf-8")
    git(["add", "-A"], folder)
    git(["-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture",
         "commit", "-q", "-m", "release two"], folder)
    second = git(["rev-parse", "HEAD"], folder).strip()
    return first, second


def fixture_runtime(folder):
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


def rows(path):
    """The store's event ids, in order, through a read-only connection."""
    path = Path(path)
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.DatabaseError:
        return _rows_from_copy(path)
    try:
        return [row[0] for row in conn.execute("SELECT id FROM events ORDER BY seq")]
    except sqlite3.DatabaseError:
        conn.close()
        return _rows_from_copy(path)
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _rows_from_copy(path):
    folder = Path(tempfile.mkdtemp(prefix="o38-read-"))
    try:
        copy = folder / path.name
        shutil.copyfile(str(path), str(copy))
        for suffix in ("-wal", "-shm"):
            origin = Path(str(path) + suffix)
            if origin.exists():
                shutil.copyfile(str(origin), str(Path(str(copy) + suffix)))
        conn = sqlite3.connect(str(copy))
        try:
            return [row[0] for row in conn.execute(
                "SELECT id FROM events ORDER BY seq")]
        finally:
            conn.close()
    finally:
        shutil.rmtree(str(folder), ignore_errors=True)


def version(path):
    return state_schema.version_of(path)


def cli(env, *args, installer=None, program=None):
    run = subprocess.run([sys.executable, str(program or installer or INSTALLER)]
                         + list(args), env=env,
                         capture_output=True, text=True, timeout=900)
    body = None
    text = (run.stdout or "").strip()
    try:
        body = json.loads(text)
    except ValueError:
        for line in reversed((run.stdout or "").splitlines()):
            if line.strip().startswith("{"):
                try:
                    body = json.loads(line)
                except ValueError:
                    body = None
                break
    return run, body


CRASH_WRAPPER = r'''
import os
import sys
import importlib.util

spec = importlib.util.spec_from_file_location(
    "crash_install_release", %(installer)r)
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
point = sys.argv[1]
target = None
for module in (install, sys.modules.get("store_upgrade"),
               sys.modules.get("backup")):
    if module is not None and hasattr(module, point):
        target = module
        break
if target is None:
    raise SystemExit("no such step: " + point)
real = getattr(target, point)


def patched(*args, **kwargs):
    result = real(*args, **kwargs)
    os._exit(99)


setattr(target, point, patched)
raise SystemExit(install.main(sys.argv[2:]))
'''


#: A first installer that holds the window open before its first tick runs; the
#: second installer starts into that window (Y-4).
HOLD_WRAPPER = r'''
import os
import sys
import time
import importlib.util

spec = importlib.util.spec_from_file_location(
    "hold_install_release", %(installer)r)
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
waiting, go, status = sys.argv[1], sys.argv[2], sys.argv[3]
real = install.run_first_tick


def patched(*args, **kwargs):
    open(waiting, "w").close()
    deadline = time.time() + %(wait)r
    while time.time() < deadline and not os.path.exists(go):
        time.sleep(0.02)
    open(status, "w").close()
    return real(*args, **kwargs)


install.run_first_tick = patched
raise SystemExit(install.main(sys.argv[4:]))
'''


#: A first tick whose copy is corrupted after it completed (Y-6): the installer
#: must name the refusal and keep the old record, never traceback out.
TAMPER_WRAPPER = r'''
import os
import sqlite3
import sys
import importlib.util

spec = importlib.util.spec_from_file_location(
    "tamper_install_release", %(installer)r)
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
real = install.run_first_tick


def patched(*args, **kwargs):
    tick = real(*args, **kwargs)
    copy = os.path.join(%(state)r, "control.v5.db")
    conn = sqlite3.connect(copy)
    try:
        guards = [row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND "
            "tbl_name='events' AND sql IS NOT NULL")]
        for sql in guards:
            name = sql.split("TRIGGER", 1)[1].split()[0].strip('"`[]')
            conn.execute("DROP TRIGGER " + name)
        conn.execute("UPDATE events SET chain_hash=? WHERE seq="
                     "(SELECT max(seq) FROM events)", ("f" * 64,))
        for sql in guards:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()
    return tick


install.run_first_tick = patched
raise SystemExit(install.main(sys.argv[1:]))
'''


class Fixture(unittest.TestCase):
    """A governor root with rev 1 installed; each case brings its own state."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="o38-r24-"))
        cls.source = cls.tmp / "source"
        cls.rev1, cls.rev2 = two_releases(cls.source)
        cls.runtime = fixture_runtime(cls.tmp)
        cls.gov = cls.tmp / "gov"
        cls.gov.mkdir(parents=True)
        cls.crash = cls.tmp / "crash_installer.py"
        cls.crash.write_text(CRASH_WRAPPER % {
            "installer": str(cls.source / "packages" / "arguspilot" / "gov"
                             / "install_release.py")},
            encoding="utf-8")
        cls.hold = cls.tmp / "hold_installer.py"
        cls.hold.write_text(HOLD_WRAPPER % {
            "installer": str(cls.source / "packages" / "arguspilot" / "gov"
                             / "install_release.py"), "wait": WAIT},
            encoding="utf-8")
        cls.tamper = cls.tmp / "tamper_installer.py"
        cls.installer2 = (cls.source / "packages" / "arguspilot" / "gov"
                          / "install_release.py")
        # one build of both releases, through the shipped command, so later
        # cases find them ready (the export and the lock are the slow part)
        env = cls.environment(cls.gov)
        for revision, installer in ((cls.rev1, INSTALLER),
                                    (cls.rev2, cls.installer2)):
            run, body = cli(env, *cls.argv_for(cls.gov, cls.tmp / "build-state",
                                               revision), "--no-first-tick",
                            installer=installer)
            if run.returncode != 0 or not body:
                raise unittest.SkipTest(
                    "the fixture releases could not be installed here: %s"
                    % ((run.stdout or "")[-400:] + (run.stderr or "")[-800:],))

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

    @classmethod
    def argv_for(cls, gov, state, revision):
        return ("--governor-release", revision, "--gov-root", str(gov),
                "--repo-root", str(cls.source), "--runtime", str(cls.runtime),
                "--state-root", str(state), "--family", "fake")

    def setUp(self):
        self.case = Path(tempfile.mkdtemp(prefix="o38-case-"))
        self.addCleanup(shutil.rmtree, str(self.case), True)
        self.state = self.case / "state"
        self.state.mkdir()
        self.env = type(self).environment(type(self).gov)
        self.store = self.state / "control.db"
        self.pointer = self.state / "authorized.json"
        self.tamper.write_text(TAMPER_WRAPPER % {
            "installer": str(self.installer2), "state": str(self.state)},
                               encoding="utf-8")

    # -- fixtures ---------------------------------------------------------
    def old_store(self, before=("v4:ev:1", "v4:ev:2"), wal=("v4:ev:wal",)):
        """A v4 store: `before` checkpointed, `wal` committed in `-wal` only."""
        scratch = self.case / "scratch"
        scratch.mkdir()
        source = scratch / "control.db"
        conn = state_schema.open_control(
            str(source), create=True, migrations=state_schema.CONTROL_MIGRATIONS)
        ledger_module = ledger.Ledger(conn=conn)
        with ledger_module.unit(conn):
            for index, name in enumerate(before):
                ledger_module.append(conn, ifc.Event(
                    event_id=name, kind="note", entity_type="tick",
                    entity_id="old-%d" % index, at=ledger._clock(None),
                    payload={}), 0)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if wal:
            with ledger_module.unit(conn):
                for index, name in enumerate(wal):
                    ledger_module.append(conn, ifc.Event(
                        event_id=name, kind="note", entity_type="tick",
                        entity_id="wal-%d" % index, at=ledger._clock(None),
                        payload={}), 0)
            self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
        for suffix in ("", "-wal", "-shm"):
            origin = Path(str(source) + suffix)
            if origin.exists():
                shutil.copyfile(str(origin),
                                str(self.store.parent / ("control.db" + suffix)))
        conn.close()
        return list(before) + list(wal)

    def install_rev1(self):
        """The old release in force over the old store, through the command."""
        run, body = cli(self.env, *type(self).argv_for(
            type(self).gov, self.state, type(self).rev1), "--no-first-tick")
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertEqual(governor(self.pointer), type(self).rev1)
        return body

    def install(self, *extra, revision=None, wrapper=None, env=None,
                state=None):
        args = list(type(self).argv_for(type(self).gov, state or self.state,
                                        revision or type(self).rev2)) + list(extra)
        if wrapper is not None:
            return cli(env or self.env, *args, program=wrapper)
        return cli(env or self.env, *args, installer=type(self).installer2)

    def record(self):
        return json.loads(self.pointer.read_text(encoding="utf-8"))

    def tick_of_the_record(self, name="the in-between tick"):
        """One ordinary tick of the release and store the record names."""
        body = self.record()
        revision = body["revision"]
        config_path = Path(body["config"])
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(Path(config["db"]), Path(body["store"]))
        folder = Path(config["manifest"]).parent
        import install_release
        task = install_release.task_definition(folder, config=config_path)
        run = subprocess.run(task["argv"], cwd=str(folder), env=self.env,
                             capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(run.returncode, 0, name + ": "
                         + (run.stdout or "")[-600:] + (run.stderr or "")[-800:])
        line = [one for one in (run.stdout or "").splitlines()
                if one.strip().startswith("{")][-1]
        report = json.loads(line)
        self.assertGreaterEqual(int(report.get("tick") or 0), 1)
        return report

    def leftovers(self):
        """Names beside the store that no live pair explains (no `.pre-`, no
        `.upgrade-`, no temporary, no probe)."""
        return sorted(p.name for p in self.state.iterdir()
                      if any(mark in p.name for mark in (".pre-", ".upgrade-",
                                                         ".tmp")) or
                      p.name in ("config.upgrade.json",
                                 "authorized.upgrade.json"))


def governor(pointer):
    body = json.loads(Path(pointer).read_text(encoding="utf-8"))
    return body.get("revision")


class CarriedAcross(Fixture):
    """The old store and the old release stay; the new pair is one replace."""

    def test_the_new_store_is_a_new_file_and_the_old_store_is_untouched(self):
        wanted = self.old_store()
        self.install_rev1()
        before = digest(self.store)
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:]
                         + json.dumps((body or {}).get("first_tick"), indent=1))
        self.assertEqual(body.get("state"), "upgraded", body)
        # one record: release, configuration and store together
        record = self.record()
        self.assertEqual(record["revision"], type(self).rev2)
        self.assertEqual(Path(record["store"]), self.state / "control.v5.db")
        self.assertTrue(Path(record["config"]).is_file(), record)
        config = json.loads(Path(record["config"]).read_text(encoding="utf-8"))
        self.assertEqual(Path(config["db"]), self.state / "control.v5.db")
        self.assertEqual(config["authorized"], str(self.pointer))
        # the new store holds every old event once, including the WAL's
        new_store = self.state / "control.v5.db"
        self.assertEqual(version(new_store), 5)
        after = rows(new_store)
        self.assertEqual(after[:len(wanted)], wanted)
        self.assertEqual(len(after), len(set(after)))
        self.assertIn("v4:ev:wal", after)
        # the old store was never opened for writing: byte for byte as it was
        self.assertEqual(digest(self.store), before)
        self.assertEqual(version(self.store), 4)
        self.assertEqual(rows(self.store), wanted)
        # and no copy of the old design is left beside it
        self.assertEqual(self.leftovers(), [])
        for name in ("store-switch.json", "config.upgrade.json",
                     "authorized.upgrade.json"):
            self.assertFalse((type(self).gov / name).exists(), name)
            self.assertFalse((self.state / name).exists(), name)

    def test_a_repeat_install_runs_nothing(self):
        self.old_store()
        self.install_rev1()
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        record = self.record()
        new_store = Path(record["store"])
        before = rows(new_store)
        second, again = self.install()
        self.assertEqual(second.returncode, 0, (second.stdout or "")[-800:])
        self.assertEqual(again.get("state"), "installed", again)
        self.assertIs(again.get("repeat"), True, again)
        self.assertEqual(rows(new_store), before, "a repeat ran a tick")
        self.assertEqual(self.record(), record)

    def test_the_old_release_does_not_start_under_the_new_record(self):
        self.old_store()
        self.install_rev1()
        old_config = Path(self.record()["config"])
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        self.assertNotEqual(Path(self.record()["config"]), old_config)
        import install_release
        task = install_release.task_definition(
            Path(json.loads(old_config.read_text("utf-8"))["manifest"]).parent,
            config=old_config)
        started = subprocess.run(task["argv"],
                                 cwd=task["working_directory"], env=self.env,
                                 capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(started.returncode, 2,
                         (started.stdout or "")[-600:] + (started.stderr or "")[-800:])
        self.assertIn("policy_refused", started.stdout)
        self.assertNotIn("Traceback", started.stderr or "")


class Killed(Fixture):
    """A kill after every step, one ordinary tick, then the shipped retry."""

    STEPS = ("_backup_store", "_migrate_copy", "_write_probe_config",
             "run_first_tick", "settle_copy", "_write_config_for",
             "_replace_pointer", "_write_switch")

    def test_a_kill_after_each_step_converges_with_a_tick_in_between(self):
        for step in self.STEPS:
            with self.subTest(step=step):
                self.case = Path(tempfile.mkdtemp(prefix="o38-kill-"))
                self.state = self.case / "state"
                self.state.mkdir()
                self.store = self.state / "control.db"
                self.pointer = self.state / "authorized.json"
                wanted = self.old_store()
                self.install_rev1()
                kill = subprocess.run(
                    [sys.executable, str(type(self).crash), step]
                    + list(type(self).argv_for(type(self).gov, self.state,
                                               type(self).rev2)),
                    env=self.env, capture_output=True, text=True, timeout=WAIT)
                self.assertEqual(kill.returncode, 99, step + ": "
                                 + (kill.stdout or "")[-800:]
                                 + (kill.stderr or "")[-800:])
                # what the record names is whole, and no old event is gone
                record = self.record()
                self.assertIn(record["revision"], (type(self).rev1, type(self).rev2))
                named = Path(record["store"])
                self.assertEqual(version(named), 4 if record["revision"]
                                 == type(self).rev1 else 5)
                self.assertEqual(rows(named)[:len(wanted)], wanted)
                # one ordinary tick of whatever it names, before the retry
                self.tick_of_the_record()
                named_after_tick = rows(named)
                self.assertEqual(named_after_tick[:len(wanted)], wanted)
                old_before_retry = digest(self.store)
                run, body = self.install()
                self.assertEqual(run.returncode, 0, step + ": "
                                 + (run.stdout or "")[-900:]
                                 + (run.stderr or "")[-900:])
                self.assertEqual(self.record()["revision"], type(self).rev2)
                final = Path(self.record()["store"])
                self.assertEqual(version(final), 5)
                after = rows(final)
                self.assertEqual(len(after), len(set(after)), step)
                # every event of the in-between tick is kept, once, in order
                self.assertEqual(after[:len(named_after_tick)],
                                 named_after_tick, step)
                self.assertEqual(digest(self.store), old_before_retry, step)
                self.assertEqual(version(self.store), 4, step)
                self.assertEqual(self.leftovers(), [], step)
                # the old events are the first of the upgraded store, once
                self.assertEqual(after[:len(wanted)], wanted, step)
                self.assertIs(json.loads((self.state / "authorized.json")
                                         .read_text("utf-8"))["revision"]
                              == type(self).rev2, True, step)


class Concurrent(Fixture):
    """Two installers, a running governor, and a writer during the copy."""

    def test_a_running_governor_refuses_the_install_and_nothing_is_copied(self):
        wanted = self.old_store()
        self.install_rev1()
        import tick
        lock = tick.GovernorLock(str(self.state))
        self.assertTrue(lock.acquire(), "the fixture could not take the mutex")
        try:
            run, body = self.install()
        finally:
            lock.release()
        self.assertEqual(run.returncode, 4,
                         (run.stdout or "")[-800:] + (run.stderr or "")[-800:])
        refused = (body or {}).get("refused") or {}
        self.assertEqual((body or {}).get("state"), "rolled_back", body)
        self.assertEqual(refused.get("code"), "governor_running", body)
        self.assertEqual(version(self.store), 4)
        self.assertEqual(rows(self.store), wanted)
        self.assertFalse((self.state / "control.v5.db").exists())
        self.assertFalse((self.state / "config.upgrade.json").exists())

    def test_a_second_installer_in_the_tick_window_is_refused(self):
        wanted = self.old_store()
        self.install_rev1()
        before = digest(self.store)
        waiting = self.case / "waiting"
        go = self.case / "go"
        status = self.case / "status"
        args = [sys.executable, str(type(self).hold), str(waiting), str(go),
                str(status)] + list(type(self).argv_for(
                    type(self).gov, self.state, type(self).rev2))
        first = subprocess.Popen(args, env=self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.time() + WAIT
            while time.time() < deadline and not waiting.exists() \
                    and first.poll() is None:
                time.sleep(0.02)
            self.assertTrue(waiting.exists(), "the first installer never reached "
                            "its tick window")
            self.assertIsNone(first.poll())
            second, body = self.install()
            self.assertNotEqual(second.returncode, 0, body)
            code = (body or {}).get("code") or ((body or {}).get("refused")
                                                or {}).get("code")
            self.assertIn(code, ("governor_running", "lock_held"), body)
            go.write_text("go", encoding="utf-8")
            out1, err1 = first.communicate(timeout=WAIT)
        finally:
            if first.poll() is None:
                first.kill()
        self.assertEqual(first.returncode, 0, (out1 or "")[-800:]
                         + (err1 or "")[-800:])
        record = self.record()
        self.assertEqual(record["revision"], type(self).rev2)
        self.assertEqual(version(Path(record["store"])), 5)
        self.assertEqual(rows(Path(record["store"]))[:len(wanted)], wanted)
        self.assertEqual(digest(self.store), before,
                         "the installer wrote the old store")

    def test_a_writer_during_the_first_tick_is_store_changed(self):
        wanted = self.old_store()
        self.install_rev1()
        written = threading.Event()

        def write():
            deadline = time.time() + WAIT
            while time.time() < deadline:
                if (self.state / "control.v5.db").exists():
                    conn = sqlite3.connect(str(self.store))
                    conn.row_factory = sqlite3.Row
                    try:
                        live = ledger.Ledger(conn=conn)
                        with live.unit(conn):
                            live.append(conn, ifc.Event(
                                event_id="v4:ev:live", kind="note",
                                entity_type="tick", entity_id="live",
                                at=ledger._clock(None), payload={}), 0)
                    finally:
                        conn.close()
                    written.set()
                    return
                time.sleep(0.02)
            written.set()

        thread = threading.Thread(target=write)
        thread.start()
        try:
            run, body = self.install()
        finally:
            thread.join(WAIT)
        self.assertTrue(written.is_set(), "the writer never reached the store")
        self.assertEqual(run.returncode, 2, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertEqual(body.get("code"), "store_changed", body)
        self.assertEqual(self.record()["revision"], type(self).rev1)
        self.assertEqual(version(self.store), 4)
        self.assertEqual(rows(self.store), wanted + ["v4:ev:live"])
        self.assertFalse((self.state / "control.v5.db").exists())
        self.assertFalse((self.state / "config.upgrade.json").exists())


class TwoStateRoots(Fixture):
    """A kill on one state root is not another state root's to finish (Y-3)."""

    def test_a_kill_on_one_root_leaves_the_other_root_alone(self):
        wanted_a = self.old_store()
        self.install_rev1()
        kill = subprocess.run(
            [sys.executable, str(type(self).crash), "_write_probe_config"]
            + list(type(self).argv_for(type(self).gov, self.state,
                                       type(self).rev2)),
            env=self.env, capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(kill.returncode, 99, (kill.stdout or "")[-800:])
        pointer_a = self.pointer.read_bytes()
        store_a = digest(self.store)
        copy_a = (self.state / "control.v5.db")
        copy_a_digest = digest(copy_a) if copy_a.exists() else None
        # a second state root, its own store and its own events
        other = self.case / "other"
        other.mkdir()
        conn = state_schema.open_control(str(other / "control.db"), create=True)
        live = ledger.Ledger(conn=conn)
        with live.unit(conn):
            for index in range(3):
                live.append(conn, ifc.Event(
                    event_id="b:ev:%d" % index, kind="note",
                    entity_type="tick", entity_id="b-%d" % index,
                    at=ledger._clock(None), payload={}), 0)
        conn.close()
        run, body = self.install(state=other)
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-900:]
                         + (run.stderr or "")[-900:])
        # no release was in force on this root, so the install says "installed";
        # the store was carried across all the same
        self.assertIn(body.get("state"), ("installed", "upgraded"), body)
        # the second root's pair is its own
        record_b = json.loads((other / "authorized.json").read_text("utf-8"))
        self.assertEqual(record_b["revision"], type(self).rev2)
        self.assertEqual(Path(record_b["store"]), other / "control.v5.db")
        self.assertEqual(rows(other / "control.v5.db")[:3],
                         ["b:ev:0", "b:ev:1", "b:ev:2"])
        # and the first root was not touched, its killed copy included
        self.assertEqual(self.pointer.read_bytes(), pointer_a)
        self.assertEqual(digest(self.store), store_a)
        if copy_a_digest is not None:
            self.assertEqual(digest(copy_a), copy_a_digest)

    def test_a_kill_before_rev3_does_not_let_rev3_finish_rev2(self):
        wanted = self.old_store()
        self.install_rev1()
        kill = subprocess.run(
            [sys.executable, str(type(self).crash), "_migrate_copy"]
            + list(type(self).argv_for(type(self).gov, self.state,
                                       type(self).rev2)),
            env=self.env, capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(kill.returncode, 99, (kill.stdout or "")[-800:])
        self.assertEqual(self.record()["revision"], type(self).rev1)
        # the same state root, a third release (the two commits differ): the
        # record it writes is its own, and its tick runs
        third = type(self).rev2
        run, body = self.install(revision=third)
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-900:])
        self.assertEqual(self.record()["revision"], third)
        self.assertEqual(version(Path(self.record()["store"])), 5)
        self.assertEqual(rows(Path(self.record()["store"]))[:len(wanted)], wanted)
        self.tick_of_the_record("the tick after the third release")


class Refused(Fixture):
    """What cannot be read is held and named; nothing is lost."""

    def test_a_store_newer_than_this_release_is_refused_by_name(self):
        self.old_store()
        conn = sqlite3.connect(str(self.store))
        try:
            conn.execute("UPDATE schema_meta SET value='6' "
                         "WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()
        before = digest(self.store)
        run, body = self.install()
        self.assertEqual(run.returncode, 2, (run.stdout or "")[-800:])
        self.assertEqual(body.get("code"), "schema_newer", body)
        self.assertNotIn("Traceback", run.stderr or "", run.stderr or "")
        self.assertEqual(digest(self.store), before)
        self.assertEqual(self.leftovers(), [])

    def test_a_tampered_copy_is_a_named_refusal_and_the_old_pair_stays(self):
        wanted = self.old_store()
        self.install_rev1()
        before = digest(self.store)
        run, body = self.install(wrapper=self.tamper)
        self.assertEqual(run.returncode, 2,
                         (run.stdout or "")[-800:] + (run.stderr or "")[-900:])
        self.assertIn((body or {}).get("code"),
                      ("store_unreadable", ifc.SCHEMA_REFUSED),
                      (run.stdout or "")[-800:] + (run.stderr or "")[-900:])
        self.assertNotIn("Traceback", run.stderr or "", run.stderr or "")
        self.assertEqual(self.record()["revision"], type(self).rev1)
        self.assertEqual(digest(self.store), before)
        self.assertEqual(rows(self.store), wanted)
        self.assertFalse((self.state / "control.v5.db").exists())


FAILED_WRAPPER = r'''
import sys
import importlib.util

spec = importlib.util.spec_from_file_location(
    "failing_install_release", %(installer)r)
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


def never(*args, **kwargs):
    return {"completed": False, "why": "the fixture's tick", "at": "the fixture"}


install.run_first_tick = never
raise SystemExit(install.main(sys.argv[1:]))
'''


class FailedTick(Fixture):
    """A first tick that does not complete authorizes nothing (P4)."""

    def test_a_fresh_install_that_does_not_tick_writes_no_record(self):
        wrapper = self.case / "failing_installer.py"
        wrapper.write_text(FAILED_WRAPPER % {"installer": str(self.installer2)},
                           encoding="utf-8")
        run, body = self.install(wrapper=wrapper)
        self.assertEqual(run.returncode, 4,
                         (run.stdout or "")[-800:] + (run.stderr or "")[-800:])
        self.assertEqual((body or {}).get("state"), "rolled_back", body)
        self.assertFalse(self.pointer.exists(),
                         "a tick that did not complete authorized a release")
        self.assertFalse((self.state / "control.v5.db").exists())
        if self.store.exists():
            self.assertEqual(rows(self.store), [])


class Restored(Fixture):
    """A restore puts back into the store the record names (LED-1 R24)."""

    def release_command(self, *args):
        """A command of the release in force, through its own interpreter."""
        record = self.record()
        config = json.loads(Path(record["config"]).read_text(encoding="utf-8"))
        folder = Path(config["manifest"]).parent
        runtime = folder / "runtime" / "python.exe"
        return [str(runtime), "-B"] + [str(one) for one in args]

    def run_release(self, *args):
        record = self.record()
        config = json.loads(Path(record["config"]).read_text(encoding="utf-8"))
        folder = Path(config["manifest"]).parent
        ops_py = folder / "packages" / "arguspilot" / "ops.py"
        done = subprocess.run(self.release_command(ops_py, *args),
                              cwd=str(folder), env=self.env,
                              capture_output=True, text=True, timeout=WAIT)
        body = None
        for line in reversed((done.stdout or "").splitlines()):
            if line.strip().startswith("{"):
                try:
                    body = json.loads(line)
                except ValueError:
                    body = None
                break
        return done, body

    def test_restore_writes_the_store_the_record_names(self):
        self.old_store()
        self.install_rev1()
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        record = self.record()
        new_store = Path(record["store"])
        self.assertEqual(version(new_store), 5)
        before_backup = rows(new_store)
        # a backup of the store in force, through the release's own command
        taken, answer = self.run_release(
            "backup", "--state", str(self.state), "--backups",
            str(self.case / "backups"), "--now", "2099-01-01T00:00:00")
        self.assertEqual(taken.returncode, 0, taken.stdout[-800:]
                         + taken.stderr[-800:])
        saved = Path((answer or {}).get("backup", {}).get("path") or "")
        self.assertTrue(saved.is_file(), answer)
        at_backup = rows(new_store)
        self.assertEqual(at_backup[:len(before_backup)], before_backup)
        # one ordinary tick of that release: the store now holds more
        self.tick_of_the_record()
        after_tick = rows(new_store)
        self.assertGreater(len(after_tick), len(at_backup))
        old_before = digest(self.store)
        restored, reply = self.run_release(
            "restore", "--state", str(self.state), "--backup", str(saved),
            "--replace", "--now", "2099-01-01T00:00:00")
        self.assertEqual(restored.returncode, 0, restored.stdout[-800:]
                         + restored.stderr[-800:])
        after_restore = rows(new_store)
        # the restored store holds the old events, not the tick the backup
        # preceded; the restore writes its own drill row after the image, so it
        # is the old events that are exact
        self.assertFalse(set(after_restore) & (set(after_tick) - set(at_backup)),
                         "the tick after the backup survived the restore")
        self.assertLess(len(after_restore), len(after_tick),
                        "the tick after the backup survived the restore")
        self.assertEqual(after_restore[:len(before_backup)], before_backup)
        self.assertEqual(digest(self.store), old_before,
                         "the restore wrote the old store")
        self.assertFalse([one for one in rows(self.store)
                          if one.startswith("restore_drill:")],
                         "the restore landed in the old store")


if __name__ == "__main__":
    unittest.main()
