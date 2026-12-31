#!/usr/bin/env python3
"""LED-1 R24 (S4-O26): one install lock, one pair, one record.

The clause (plan lines 130 and 664): a schema change runs on a copy of the
database; the old file and the old release stay until the new governor completes
a tick, and come back if it does not; a failed schema change brings the old
release back.

What the shipped command must hold, each node at the command or through the real
`tick.Governor`:

* one install lock, the governor's own mutex, before anything is copied: a
  running governor refuses the install by name;
* the copy is SQLite's own backup (a committed `-wal` event is in it) and the old
  store is set aside as one trio (`-wal`/`-shm` with it), never left beside the
  new store;
* the old store is unchanged since the copy (count, head and the file's own
  bytes, `-wal` included) or the switch starts over;
* the store and the authorized release are one decision under one record, and a
  kill at any step converges to the old pair or the new pair;
* the record closes after success and does not block a later schema version;
* a store that cannot be read, or one newer than this code, is refused by name;
* two real installers: one is refused by name, the other completes.

The fixture notes the existing upgrade file names are kept: a release is built
from two commits of one source (rev 1 installed first), the runtime is the
five-file copy of `test_store_upgrade.py`, and the standard library comes from
`PYTHONHOME`.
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
import test_store_upgrade as base  # noqa: E402

GOV = _REPO / "packages" / "arguspilot" / "gov"
INSTALLER = GOV / "install_release.py"
WAIT = 120.0


import contextlib  # noqa: E402


@contextlib.contextmanager
def no_bytecode_prefix():
    """Run an in-process governor as a hand start: no prefix, no writing flag.

    The suite may be run from a shell that exports a cache prefix (the lane's
    tail unsets both, but a developer's shell often holds one). A hand start of
    a release is the `unstarted` state the tick names and runs; a prefix with
    files in it is a refusal, so the two variables are put back afterwards.
    """
    saved = {name: os.environ.pop(name, None)
             for name in ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")}
    prefix = getattr(sys, "pycache_prefix", None)
    sys.pycache_prefix = None
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value
        sys.pycache_prefix = prefix


def two_commits(folder):
    """One source, two releases: the second differs only in a tracked file."""
    first = base.build_source(folder)
    (folder / "versions.lock.json").write_text('{"rev": 2}\n', encoding="utf-8")
    base.git(["add", "-A"], folder)
    base.git(["-c", "user.email=fixture@example.invalid",
              "-c", "user.name=fixture", "commit", "-q", "-m", "release two"],
             folder)
    return first, base.git(["rev-parse", "HEAD"], folder).strip()


def rows(path):
    """The store's event ids, in order, through a read-only connection.

    Read-only matters: a read-write connection closing checkpoints the store's
    WAL, which would change the very fingerprint the next install compares.
    """
    path = Path(path)
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.DatabaseError:
        return _rows_from_copy(path)
    try:
        return [row[0] for row in conn.execute(
            "SELECT id FROM events ORDER BY seq")]
    except sqlite3.DatabaseError:
        conn.close()
        return _rows_from_copy(path)
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _rows_from_copy(path):
    """A store whose WAL cannot be read in place: inspect a copy of the trio."""
    folder = Path(tempfile.mkdtemp(prefix="r24-read-"))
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


class Upgrade(unittest.TestCase):
    """A governor root with rev 1 installed; each case brings its own store."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="gov-r24-"))
        cls.source = cls.tmp / "source"
        cls.rev1, cls.rev2 = two_commits(cls.source)
        cls.runtime = base.fixture_runtime(cls.tmp)
        cls.gov = cls.tmp / "gov"
        cls.gov.mkdir(parents=True)
        cls.gov2 = cls.tmp / "gov2"
        cls.gov2.mkdir(parents=True)
        cls.state = cls.tmp / "state"
        cls.state2 = cls.tmp / "state2"
        # rev 1 is the release in force: installed and authorized in both roots
        for gov, state in ((cls.gov, cls.state), (cls.gov2, cls.state2)):
            run, body = base.cli(cls.environment(gov),
                                 *cls.argv_for(gov, state, cls.rev1),
                                 "--no-first-tick")
            if run.returncode != 0 or not body:
                raise unittest.SkipTest(
                    "the fixture release could not be installed here: %s"
                    % ((run.stdout or "")[-400:] + (run.stderr or "")[-800:],))
        cls.crash = cls.tmp / "crash_installer.py"
        cls.crash.write_text(CRASH_WRAPPER, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "tmp", None) is not None:
            base.remove(cls.tmp)

    @staticmethod
    def environment(gov):
        return base.Prepared.environment(gov)

    @classmethod
    def argv_for(cls, gov, state, revision):
        return ("--governor-release", revision, "--gov-root", str(gov),
                "--repo-root", str(cls.source), "--runtime", str(cls.runtime),
                "--state-root", str(state), "--family", "fake")

    def setUp(self):
        self.case = Path(tempfile.mkdtemp(prefix="gov-r24-case-"))
        self.addCleanup(shutil.rmtree, str(self.case), True)
        self.state = self.case / "state"
        self.state.mkdir(parents=True)
        self.gov = type(self).gov
        self.env = type(self).environment(self.gov)
        self.store = self.state / "control.db"
        # a case starts with no record owed: the shared root keeps the closed
        # records of the cases before it
        for name in ("store-switch.json", "config.upgrade.json",
                     "authorized.upgrade.json"):
            try:
                (self.gov / name).unlink()
            except FileNotFoundError:
                pass

    # -- fixtures ---------------------------------------------------------
    def old_store(self, before=("v1:ev:1", "v1:ev:2"),
                  wal=("v1:ev:wal",)):
        """A v1 store: `before` checkpointed, `wal` committed in `-wal` only."""
        scratch = self.case / "scratch"
        scratch.mkdir()
        source = scratch / "control.db"
        conn = state_schema.open_control(
            str(source), create=True,
            migrations=state_schema.CONTROL_MIGRATIONS[:1])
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
        # the trio as a killed governor leaves it: the main file plus its WAL
        for suffix in ("", "-wal", "-shm"):
            origin = Path(str(source) + suffix)
            if origin.exists():
                shutil.copyfile(str(origin),
                                str(self.store.parent / ("control.db" + suffix)))
        conn.close()
        return list(before) + list(wal)

    def install(self, *extra, revision=None):
        return base.cli(
            self.env, *type(self).argv_for(self.gov, self.state,
                                           revision or type(self).rev2), *extra)

    def leftovers(self):
        sidecars = ("control.db", "control.db-wal", "control.db-shm")
        return sorted(p.name for p in self.state.glob("*.db*")
                      if p.name not in sidecars)

    def live_record(self):
        path = self.gov / "store-switch.json"
        return json.loads(path.read_text("utf-8")) if path.is_file() else None

    # -- one install lock ------------------------------------------------
    def test_a_running_governor_is_refused_by_name_and_nothing_is_copied(self):
        wanted = self.old_store()
        import tick as tick_module
        lock = tick_module.GovernorLock(str(self.state))
        self.assertTrue(lock.acquire(), "the fixture could not take the mutex")
        try:
            run, body = self.install()
        finally:
            lock.release()
        self.assertEqual(run.returncode, 4,
                         (run.stdout or "")[-800:] + (run.stderr or "")[-800:])
        self.assertEqual(body.get("state"), "rolled_back", body)
        refused = body.get("refused") or body.get("first_tick") or {}
        self.assertEqual(refused.get("code"), "governor_running", body)
        self.assertEqual(version(self.store), 1)
        self.assertEqual(rows(self.store), wanted)
        self.assertEqual(self.leftovers(), [])
        self.assertFalse((self.gov / "store-switch.json").exists())
        self.assertFalse((self.gov / "config.upgrade.json").exists())

    def test_two_real_installers_one_is_refused_by_name(self):
        wanted = self.old_store()
        state = self.case / "shared"
        state.mkdir()
        for suffix in ("", "-wal", "-shm"):
            origin = Path(str(self.store) + suffix)
            if origin.exists():
                shutil.copyfile(str(origin), str(state / ("control.db" + suffix)))
        args = [sys.executable, str(INSTALLER)] + list(type(self).argv_for(
            type(self).gov2, state, type(self).rev2))
        env = type(self).environment(type(self).gov2)
        first = subprocess.Popen(args, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            partial = Path(type(self).gov2) / "releases" / (
                type(self).rev2 + ".partial")
            deadline = time.time() + WAIT
            while time.time() < deadline and not partial.exists() \
                    and first.poll() is None:
                time.sleep(0.02)
            self.assertIsNone(first.poll(), "the first installer ended before "
                              "the second started")
            second = subprocess.Popen(args, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True)
            out2, err2 = second.communicate(timeout=WAIT)
            out1, err1 = first.communicate(timeout=WAIT)
        finally:
            if first.poll() is None:
                first.kill()
        self.assertNotIn("Traceback", err2, err2[-800:])
        body2 = None
        for line in reversed((out2 or "").splitlines()):
            if line.strip().startswith("{"):
                try:
                    body2 = json.loads(line)
                except ValueError:
                    body2 = None
                break
        if body2 is None:
            body2 = json.loads(out2) if (out2 or "").strip() else {}
        refused = body2.get("refused") or {}
        self.assertIn(body2.get("code") or refused.get("code"),
                      ("governor_running", "lock_held"), body2)
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual(first.returncode, 0, (out1 or "")[-800:]
                         + (err1 or "")[-800:])
        final = json.loads(out1)
        self.assertEqual(final.get("state"), "upgraded", final)
        self.assertEqual(version(state / "control.db"),
                         state_schema.CONTROL_VERSION)
        self.assertEqual(rows(state / "control.db")[:len(wanted)], wanted)

    # -- the copy and the old trio --------------------------------------
    def test_a_wal_store_keeps_every_event_and_sets_the_old_trio_aside(self):
        wanted = self.old_store()
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertEqual(body.get("state"), "upgraded", body)
        self.assertEqual(version(self.store), state_schema.CONTROL_VERSION)
        after = rows(self.store)
        self.assertEqual(after[:len(wanted)], wanted)
        self.assertEqual(len(after), len(set(after)))
        # the old store is whole: the main file and the WAL it committed into
        pre = self.store.with_name("control.db.pre-1")
        self.assertTrue(pre.is_file(), self.leftovers())
        self.assertTrue(Path(str(pre) + "-wal").is_file(), self.leftovers())
        self.assertEqual(rows(pre), wanted)
        # and no old WAL was left beside the new store
        wal = Path(str(self.store) + "-wal")
        self.assertFalse(wal.exists() and wal.stat().st_size, self.leftovers())
        self.assertEqual([name for name in self.leftovers()
                          if ".upgrade-" in name], [])
        self.assertIs(self.live_record()["switched"], True)

    def test_a_writer_during_the_first_tick_is_refused_by_name(self):
        wanted = self.old_store()
        written = threading.Event()

        def write():
            deadline = time.time() + WAIT
            while time.time() < deadline:
                copied = list(self.state.glob("control.upgrade-*.db"))
                if copied or (self.gov / "store-switch.json").exists():
                    conn = sqlite3.connect(str(self.store))
                    conn.row_factory = sqlite3.Row
                    try:
                        live = ledger.Ledger(conn=conn)
                        with live.unit(conn):
                            live.append(conn, ifc.Event(
                                event_id="v1:ev:live", kind="note",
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
        self.assertEqual(version(self.store), 1)
        self.assertEqual(rows(self.store), wanted + ["v1:ev:live"])
        self.assertEqual(self.leftovers(), [])
        self.assertFalse((self.gov / "store-switch.json").exists())

    # -- named refusals ---------------------------------------------------
    def test_a_store_newer_than_this_release_is_refused_by_name(self):
        shutil.copyfile(str(type(self).state / "control.db"), str(self.store))
        conn = sqlite3.connect(str(self.store))
        try:
            conn.execute("UPDATE schema_meta SET value='5' "
                         "WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()
        before = base.digest(self.store)
        run, body = self.install()
        self.assertEqual(run.returncode, 2, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertEqual(body.get("code"), "schema_newer", body)
        self.assertNotIn("Traceback", run.stderr or "", run.stderr or "")
        self.assertEqual(base.digest(self.store), before)
        self.assertEqual(self.leftovers(), [])

    # -- a kill after every step -----------------------------------------
    def test_a_kill_after_each_step_converges_to_one_pair_and_one_copy(self):
        points = ("prepare", "change_schema", "run_first_tick",
                  "_begin_switch", "_set_aside", "_place", "_close_pair")
        for point in points:
            with self.subTest(point=point):
                self.case = Path(tempfile.mkdtemp(prefix="gov-r24-kill-"))
                self.state = self.case / "state"
                self.state.mkdir(parents=True)
                self.store = self.state / "control.db"
                wanted = self.old_store()
                kill = subprocess.run(
                    [sys.executable, str(type(self).crash), point]
                    + list(type(self).argv_for(self.gov, self.state,
                                               type(self).rev2)),
                    env=self.env, capture_output=True, text=True, timeout=WAIT)
                self.assertEqual(kill.returncode, 99, (kill.stdout or "")[-800:]
                                 + (kill.stderr or "")[-800:])
                self.assert_old_or_new(point, wanted)
                run, body = self.install()
                self.assertEqual(run.returncode, 0, point + ": "
                                 + (run.stdout or "")[-800:]
                                 + (run.stderr or "")[-800:])
                self.assertEqual(body.get("state"), "upgraded", (point, body))
                self.assertEqual(version(self.store),
                                 state_schema.CONTROL_VERSION)
                after = rows(self.store)
                self.assertEqual(after[:len(wanted)], wanted, point)
                self.assertEqual(len(after), len(set(after)), point)
                self.assertIs(self.live_record()["switched"], True)
                self.assertEqual([name for name in self.leftovers()
                                  if ".upgrade-" in name], [], point)

    def assert_old_or_new(self, point, wanted):
        """After the kill the pair is readable, and no old event is gone."""
        heads = [self.gov / "authorized.json"]
        record = self.live_record()
        if self.store.is_file():
            found = version(self.store)
            if found == 1:
                self.assertEqual(rows(self.store)[:len(wanted)], wanted, point)
            else:
                self.assertEqual(found, state_schema.CONTROL_VERSION,
                                 (point, self.leftovers()))
                self.assertEqual(rows(self.store)[:len(wanted)], wanted, point)
        if record is not None and record.get("state") == "switching":
            pre = self.store.with_name("control.db.pre-1")
            if not self.store.is_file():
                self.assertTrue(pre.is_file(), (point, self.leftovers()))
                self.assertEqual(rows(pre), wanted, point)

    # -- the record closes and does not block the next one -----------------
    def test_a_closed_record_does_not_block_a_second_state_root(self):
        wanted = self.old_store()
        other = self.case / "other"
        other.mkdir()
        for suffix in ("", "-wal", "-shm"):
            origin = Path(str(self.store) + suffix)
            if origin.exists():
                shutil.copyfile(str(origin),
                                str(other / ("control.db" + suffix)))
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        self.assertIs(self.live_record()["switched"], True)
        run, body = base.cli(
            self.env, *type(self).argv_for(self.gov, other, type(self).rev2))
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertIn(body.get("state"), ("upgraded", "installed"), body)
        second = other / "control.db"
        self.assertEqual(version(second), state_schema.CONTROL_VERSION)
        self.assertEqual(rows(second)[:len(wanted)], wanted)
        switch = self.live_record()
        self.assertIs(switch["switched"], True)
        self.assertEqual(Path(switch["from"]).parent, other)

    # -- a second tick, through the real governor ------------------------
    def test_a_crash_in_the_switch_then_a_real_tick_withdraws_nothing(self):
        wanted = self.old_store()
        kill = subprocess.run(
            [sys.executable, str(type(self).crash), "_place"]
            + list(type(self).argv_for(self.gov, self.state, type(self).rev2)),
            env=self.env, capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(kill.returncode, 99, (kill.stdout or "")[-800:])
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        before = rows(self.store)
        self.assertEqual(before[:len(wanted)], wanted)
        import tick as tick_module
        config = json.loads((self.gov / "config.json").read_text("utf-8"))
        config["adapters"] = "fake"
        governor = tick_module.Governor(config)
        try:
            with no_bytecode_prefix():
                report = governor.run_tick()
        finally:
            governor.close()
        self.assertGreaterEqual(int(report.tick), 1)
        after = rows(self.store)
        self.assertEqual(after[:len(wanted)], wanted)
        self.assertEqual(len(after), len(set(after)))
        self.assertEqual(after[:len(before)], before)


CRASH_WRAPPER = r'''
import os
import sys
import importlib.util

spec = importlib.util.spec_from_file_location(
    "crash_install_release", os.path.join(%(gov)r, "install_release.py"))
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
import backup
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
''' % {"gov": str(GOV)}


if __name__ == "__main__":
    unittest.main()
