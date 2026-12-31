#!/usr/bin/env python3
"""S4-O46: the schema-upgrade remainders AJ-1..AJ-4 (S4 review round 2, Part AJ).

Every node runs the shipped paths: `gov/install_release.py` as a process, the
installed release's own commands through its own interpreter, and the real tick
of whatever `authorized.json` names. The fixture it builds on is S4-O38's: a
v4 `rev1` and a v5 `rev2` (a real fifth migration), installed through the
shipped command, with a real `control.db` between them.

Nodes in this file:

* `PointerReaders` -- AJ-2: after a clean upgrade, the release's own `ask.py`
  and the real tick that closes a session with a synthetic key both follow
  `authorized.json` to `control.v5.db`; the incident the close opens is in that
  store, not in the old one.
* `Rehearsal` -- AJ-1: the first tick on the copy runs in a folder of its own
  and leaves no live folder touched, on a failed rehearsal and at a kill.
* `Shims` -- AJ-3: a failed or deferred upgrade leaves the operator's `.cmd`
  names on the release in force.
* `TaskConfig` -- AJ-4: a release's own task definition takes its configuration
  from the pointer.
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
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import state_schema  # noqa: E402
import store_upgrade  # noqa: E402
import test_store_upgrade_pointer as o38  # noqa: E402
import gov_kit  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import tick  # noqa: E402

REHEARSAL = getattr(store_upgrade, "REHEARSAL_DIR", "rehearsal")

GOV = o38.GOV
WAIT = o38.WAIT
LANE = "s7a/lane-o46"
LOG = ('{"type": "context.append_message", "message": {"role": "user", '
       '"id": "m-1", "content": "an owner message"}}\n')


def synthetic():
    """A provider-key shape, assembled at run time: no literal in this file."""
    tail = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    return "".join(["s", "k", "-", "live", "-"]) + tail


def last_json(text):
    for line in reversed((text or "").splitlines()):
        if line.strip().startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


class Fixture(o38.Fixture):
    """S4-O38's fixture: rev1 (v4) and rev2 (v5) built once per module."""

    def record_config(self):
        record = self.record()
        return Path(record["config"]), json.loads(
            Path(record["config"]).read_text(encoding="utf-8"))

    def release_folder(self):
        _path, config = self.record_config()
        return Path(config["manifest"]).parent

    def migrate_incidents(self):
        """A store the governor runs on is migrated (AJ-2's precondition)."""
        import incidents_migrate
        conn = state_schema.open_control(str(self.store))
        try:
            incidents_migrate.import_no_source(
                conn, actor="o46", source_id="o46:fixture", role="owner",
                reason="the fixture's store has no JSON source")
        finally:
            conn.close()

    def run_release(self, *args):
        """One command of the release the record names, its own interpreter."""
        folder = self.release_folder()
        runtime = folder / "runtime" / "python.exe"
        done = subprocess.run([str(runtime), "-B"] + [str(one) for one in args],
                              cwd=str(folder), env=self.env,
                              capture_output=True, text=True, timeout=WAIT)
        return done, last_json(done.stdout)

    def upgraded(self):
        """rev1 in force over a v4 store, then the real v5 upgrade tick."""
        self.old_store()
        self.migrate_incidents()
        self.install_rev1()
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-900:]
                         + (run.stderr or "")[-900:])
        self.assertEqual(body.get("state"), "upgraded", body)
        return body

    def store_rows(self, path, sql, args=()):
        conn = sqlite3.connect(str(path))
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()


class PointerReaders(Fixture):
    """AJ-2: every reader of the store follows the record, not a file name."""

    def test_the_release_ask_follows_the_record(self):
        self.upgraded()
        ask_file = self.case / "ask.json"
        ask_file.write_text(json.dumps({
            "kind": "question",
            "questions": [{"id": "q1", "text": "Proceed?",
                           "options": ["yes", "no"]}]}), encoding="utf-8")
        done, answer = self.run_release(
            "packages/arguspilot/ask.py", "filter", "--state", str(self.state),
            "--ask", str(ask_file), "--repo", str(_REPO))
        self.assertEqual(done.returncode, 0, (done.stdout or "")[-900:]
                         + (done.stderr or "")[-900:])
        self.assertIs((answer or {}).get("ok"), True, answer)
        self.assertNotIn("Traceback", done.stderr or "", done.stderr or "")

    def test_a_secret_close_on_the_upgraded_store_opens_an_incident(self):
        self.upgraded()
        sid = "sess-o46-secret"
        folder = self.case / sid
        folder.mkdir()
        log = folder / "wire.jsonl"
        log.write_text(LOG + '{"text":"key %s"}\n' % synthetic(),
                       encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        new_store = self.state / "control.v5.db"
        conn = sqlite3.connect(str(new_store))
        try:
            conn.execute(
                "INSERT INTO sessions(sid, name, state, lane) VALUES(?, ?, "
                "'active', ?)", (sid, ">> %s" % LANE, LANE))
            conn.commit()
        finally:
            conn.close()
        ended = self.state / "ended"
        ended.mkdir(parents=True, exist_ok=True)
        (ended / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}),
            encoding="utf-8")
        report = self.tick_of_the_record("the tick after the upgrade")
        closed = [one for one in report.get("sessions") or []
                  if one.get("sid") == sid]
        self.assertEqual(len(closed), 1, report.get("sessions"))
        scan = closed[0].get("scan") or {}
        self.assertEqual(scan.get("state"), "incident", closed[0])
        self.assertTrue(scan.get("rules"), closed[0])
        opened = self.store_rows(
            new_store, "SELECT lane, status FROM incidents WHERE lane=?",
            (LANE,))
        self.assertEqual(opened, [(LANE, "open")])
        self.assertEqual(self.store_rows(
            self.store, "SELECT count(*) FROM incidents"), [(0,)])


class Rehearsal(Fixture):
    """AJ-1: the first tick on the copy is a rehearsal in a folder of its own."""

    FOLDERS = ("ended", "spool", "markers-aside", "sessions", "backups")

    def live_files(self):
        """Every live file the rehearsal must not change, by absolute path."""
        files = {}
        roots = [self.state / name for name in self.FOLDERS]
        roots.append(self.gov / "custody")
        for root in roots:
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    files[str(path)] = o38.digest(path)
        snapshot = self.state / "snapshot.json"
        if snapshot.is_file():
            files[str(snapshot)] = o38.digest(snapshot)
        return files

    def seed_live(self, sid="sess-live", key=None):
        """A live state root the discarded probe tick used to consume."""
        folder = self.case / sid
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "wire.jsonl"
        log.write_text(LOG + (('{"text":"key %s"}\n' % key) if key else ""),
                       encoding="utf-8")
        trace = folder / "trace.db"
        state_schema.open_trace(trace, create=True).close()
        conn = sqlite3.connect(str(self.store))
        try:
            conn.execute(
                "INSERT INTO sessions(sid, name, state, lane) VALUES(?, ?, "
                "'active', ?)", (sid, ">> %s" % LANE, LANE))
            conn.commit()
        finally:
            conn.close()
        ended = self.state / "ended"
        ended.mkdir(parents=True, exist_ok=True)
        (ended / ("%s.json" % sid)).write_text(json.dumps(
            {"sid": sid, "log": str(log), "trace": str(trace)}),
            encoding="utf-8")
        for name, text in (("spool/req-1.json", '{"req": 1}'),
                           ("markers-aside/old.json", '{"old": 1}'),
                           ("sessions/lane-a.json", '{"lane": "a"}'),
                           ("backups/b-1.json", '{"backup": 1}')):
            path = self.state / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        (self.state / "snapshot.json").write_text(json.dumps({
            "schema": "bvh.snapshot/v1", "tick": 1,
            "tick_at": "2026-01-01T00:00:00", "payload": {}}),
            encoding="utf-8")
        live_custody = self.gov / "custody" / sid
        live_custody.mkdir(parents=True, exist_ok=True)
        (live_custody / "wire.jsonl.keep").write_text("kept\n",
                                                      encoding="utf-8")
        return log

    def crash_at(self, step):
        kill = subprocess.run(
            [sys.executable, str(type(self).crash), step]
            + list(type(self).argv_for(type(self).gov, self.state,
                                       type(self).rev2)),
            env=self.env, capture_output=True, text=True, timeout=WAIT)
        self.assertEqual(kill.returncode, 99, step + ": "
                         + (kill.stdout or "")[-800:]
                         + (kill.stderr or "")[-800:])

    def test_the_probe_config_is_a_rehearsal_in_its_own_folder(self):
        self.old_store()
        self.migrate_incidents()
        self.install_rev1()
        self.seed_live()
        before = self.live_files()
        self.crash_at("_write_probe_config")
        self.assertEqual(self.live_files(), before)
        probe = json.loads((self.state / store_upgrade.PROBE_CONFIG)
                           .read_text(encoding="utf-8"))
        self.assertIs(probe.get("rehearsal"), True, probe)
        folder = self.state / REHEARSAL
        for key in ("state", "spool", "custody", "sessions", "backups"):
            named = Path(probe[key])
            self.assertTrue(named == folder or folder in named.parents,
                            "%s is not under the probe's folder: %r"
                            % (key, probe[key]))
        self.assertEqual(Path(probe["db"]), self.state / "control.v5.db")
        self.assertEqual(Path(probe["lock_root"]), self.state / "control.v5.db")
        self.assertEqual(Path(probe["authorized"]),
                         self.state / store_upgrade.PROBE_AUTHORIZED)
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-900:])
        self.assertEqual(self.live_files(), before)
        self.assertFalse(folder.exists())
        self.assertFalse((self.state / store_upgrade.PROBE_CONFIG).exists())

    STEPS = ("sweep", "fingerprint", "_backup_store", "_migrate_copy",
             "_write_probe_config", "run_first_tick", "settle_copy",
             "drop_probe", "_write_config_for", "_replace_pointer",
             "_write_switch", "_write_definition")

    def test_every_kill_step_leaves_every_live_folder_identical(self):
        for step in self.STEPS:
            with self.subTest(step=step):
                self.case = Path(tempfile.mkdtemp(prefix="o46-kill-"))
                self.addCleanup(shutil.rmtree, str(self.case), True)
                self.state = self.case / "state"
                self.state.mkdir()
                self.store = self.state / "control.db"
                self.pointer = self.state / "authorized.json"
                self.old_store()
                self.migrate_incidents()
                self.install_rev1()
                sid = "sess-%s" % step.strip("_")
                self.seed_live(sid)
                before = self.live_files()
                self.crash_at(step)
                self.assertEqual(self.live_files(), before, step)
                self.assertTrue(
                    (self.state / "ended" / ("%s.json" % sid)).exists(), step)
                expected = (type(self).rev1 if step in self.STEPS[
                    :self.STEPS.index("_replace_pointer")] else type(self).rev2)
                self.assertEqual(self.record()["revision"], expected, step)

    def test_a_failed_rehearsal_leaves_every_live_folder_identical(self):
        wanted = self.old_store()
        self.migrate_incidents()
        self.install_rev1()
        sid = "sess-store-changed"
        self.seed_live(sid)
        before = self.live_files()
        written = threading.Event()

        def write():
            deadline = time.time() + WAIT
            while time.time() < deadline:
                if (self.state / "control.v5.db").exists():
                    conn = sqlite3.connect(str(self.store))
                    conn.row_factory = sqlite3.Row
                    try:
                        live = ledger_module.Ledger(conn=conn)
                        with live.unit(conn):
                            live.append(conn, ifc.Event(
                                event_id="v4:ev:live", kind="note",
                                entity_type="tick", entity_id="live",
                                at=ledger_module._clock(None), payload={}), 0)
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
        self.assertEqual(self.live_files(), before)
        self.assertEqual(self.record()["revision"], type(self).rev1)
        self.assertEqual(o38.rows(self.store), wanted + ["v4:ev:live"])
        self.assertFalse((self.state / "control.v5.db").exists())
        self.assertFalse((self.state / REHEARSAL).exists())
        self.assertTrue((self.state / "ended" / ("%s.json" % sid)).exists())

    def test_a_kill_after_the_probe_tick_leaves_every_live_folder_identical(self):
        wanted = self.old_store()
        self.migrate_incidents()
        self.install_rev1()
        sid = "sess-kill"
        self.seed_live(sid)
        before = self.live_files()
        self.crash_at("run_first_tick")
        self.assertEqual(self.live_files(), before)
        self.assertTrue((self.state / "ended" / ("%s.json" % sid)).exists())
        self.assertTrue((self.state / "control.v5.db").exists())
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-900:]
                         + (run.stderr or "")[-900:])
        self.assertEqual(body.get("state"), "upgraded", body)
        self.assertEqual(self.live_files(), before)
        # the real tick after the switch is the one that closes it, once
        report = self.tick_of_the_record("the tick after the switch")
        self.assertEqual(report.get("sessions")[0].get("sid"), sid)
        moved = self.state / "markers-aside" / ("%s.json" % sid)
        self.assertTrue(moved.is_file(), sorted(
            one.name for one in (self.state / "markers-aside").glob("*")))
        new_store = self.state / "control.v5.db"
        closed = self.store_rows(
            new_store, "SELECT count(*) FROM events WHERE "
            "id LIKE 'session_end:%'")
        self.assertEqual(closed, [(1,)])


class RehearsalDoors(gov_kit.GovCase):
    """AJ-1: the one switch is asked at the remote writer and the host adapter."""

    def incident(self):
        self.conn.execute(
            "INSERT INTO incidents(id, lane, session, target, rules, status, "
            "opened_at) VALUES('inc-o46', ?, NULL, 'a/host.log', ?, 'open', "
            "'2026-12-31T00:00:00')",
            (LANE, json.dumps(["scan_key"])))
        self.conn.commit()

    def test_the_doors_refuse_and_nothing_leaves_the_folder(self):
        probe = store_upgrade.upgrade_config(
            self.roots.state, self.roots.db, self.roots.config(),
            self.roots.revision)
        config = json.loads(Path(probe).read_text(encoding="utf-8"))
        self.incident()
        governor = tick.Governor(config)
        self.addCleanup(governor.close)
        fake = governor.host.fake
        tracker = governor._raw_tracker
        before_comments = sum(len(rows) for rows in tracker.comments.values())
        before_requests = len(fake.requests)
        report = governor.run_tick()
        self.assertGreaterEqual(int(report.tick or 0), 1, report)
        after_comments = sum(len(rows) for rows in tracker.comments.values())
        self.assertEqual(after_comments, before_comments,
                         "a rehearsal posted a comment")
        posted = [row for row in fake.requests[before_requests:]
                  if row.get("method") != "GET"]
        self.assertEqual(posted, [], "a rehearsal called the host")


class Shims(Fixture):
    """AJ-3: the operator's names follow the pointer, never a failed tick."""

    def shim(self):
        return type(self).gov / "bin" / "arguspilot.cmd"

    def shim_status(self):
        done = subprocess.run(["cmd", "/c", str(self.shim()), "status",
                               "--state", str(self.state)],
                              env=self.env, capture_output=True, text=True,
                              timeout=WAIT)
        return done, last_json(done.stdout)

    def failing_tick(self):
        path = self.case / "failing_installer.py"
        path.write_text(o38.FAILED_WRAPPER % {"installer": str(self.installer2)},
                        encoding="utf-8")
        return path

    def test_a_failed_first_tick_leaves_the_names_on_the_release_in_force(self):
        self.old_store()
        self.migrate_incidents()
        self.install_rev1()
        before = self.shim().read_bytes()
        task_before = (type(self).gov / "task.json").read_bytes()
        run, body = self.install(wrapper=self.failing_tick())
        self.assertEqual(run.returncode, 4, (run.stdout or "")[-800:])
        self.assertEqual((body or {}).get("state"), "rolled_back", body)
        self.assertEqual(self.shim().read_bytes(), before,
                         "a failed tick rewrote the operator's .cmd")
        self.assertEqual((type(self).gov / "task.json").read_bytes(),
                         task_before, "a failed tick rewrote the definition")
        done, answer = self.shim_status()
        self.assertEqual(done.returncode, 0, (done.stdout or "")[-800:]
                         + (done.stderr or "")[-800:])
        self.assertNotIn("upgrade_required", done.stdout or "")
        self.assertIs((answer or {}).get("ok", True), True, answer)

    def test_a_deferred_upgrade_leaves_the_names_on_the_release_in_force(self):
        self.old_store()
        self.migrate_incidents()
        self.install_rev1()
        before = self.shim().read_bytes()
        run, body = self.install("--no-first-tick")
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-800:])
        self.assertEqual((body or {}).get("state"), "installed", body)
        self.assertEqual(((body or {}).get("store_deferred") or {}).get("state"),
                         "deferred", body)
        self.assertEqual(self.shim().read_bytes(), before,
                         "a deferred upgrade rewrote the operator's .cmd")
        done, answer = self.shim_status()
        self.assertEqual(done.returncode, 0, (done.stdout or "")[-800:]
                         + (done.stderr or "")[-800:])
        self.assertIs((answer or {}).get("ok", True), True, answer)


class TaskConfig(Fixture):
    """AJ-4: a release's own task takes its configuration from the pointer."""

    def default_state(self):
        return type(self).gov / "state"

    def argv_default(self, revision):
        """The install of the default state root: no `--state-root`."""
        return ("--governor-release", revision, "--gov-root",
                str(type(self).gov), "--repo-root", str(type(self).source),
                "--runtime", str(type(self).runtime), "--family", "fake")

    def make_old_store(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = state_schema.open_control(str(path), create=True)
        live = ledger_module.Ledger(conn=conn)
        with live.unit(conn):
            for index in range(2):
                live.append(conn, ifc.Event(
                    event_id="v4:ev:%d" % index, kind="note",
                    entity_type="tick", entity_id="old-%d" % index,
                    at=ledger_module._clock(None), payload={}), 0)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()

    def install_default(self, revision, *extra):
        return o38.cli(self.env, *self.argv_default(revision), *extra,
                       installer=(o38.INSTALLER if revision == type(self).rev1
                                  else self.installer2))

    def test_the_releases_task_takes_its_config_from_the_pointer(self):
        state = self.default_state()
        if state.exists():
            o38.remove(state)
        self.make_old_store(state / "control.db")
        first, one = self.install_default(type(self).rev1, "--no-first-tick")
        self.assertEqual(first.returncode, 0, (first.stdout or "")[-800:]
                         + (first.stderr or "")[-800:])
        run, body = self.install_default(type(self).rev2)
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-900:]
                         + (run.stderr or "")[-900:])
        self.assertEqual(body.get("state"), "upgraded", body)
        record = json.loads((state / "authorized.json").read_text("utf-8"))
        import install_release
        folder = Path(json.loads(Path(record["config"]).read_text("utf-8"))
                      ["manifest"]).parent
        task = install_release.task_definition(folder)
        argv = [str(one) for one in task["argv"]]
        named = argv[argv.index("--config") + 1]
        self.assertEqual(os.path.normcase(named),
                         os.path.normcase(record["config"]), task)
        deadman = install_release.deadman_definition(folder)
        self.assertIn(os.path.normcase(record["config"]),
                      os.path.normcase(deadman["arguments"]), deadman)
        done = subprocess.run(task["argv"], cwd=task["working_directory"],
                              env=self.env, capture_output=True, text=True,
                              timeout=WAIT)
        self.assertEqual(done.returncode, 0, (done.stdout or "")[-900:]
                         + (done.stderr or "")[-900:])
        report = last_json(done.stdout)
        self.assertGreaterEqual(int((report or {}).get("tick") or 0), 1,
                                done.stdout[-900:])


class ViewsRecord(unittest.TestCase):
    """The S4 review's note: a broken record is a named refusal, no traceback."""

    def setUp(self):
        self.case = Path(tempfile.mkdtemp(prefix="o46-views-"))
        self.addCleanup(shutil.rmtree, str(self.case), True)
        self.state = self.case / "state"
        self.state.mkdir()
        conn = state_schema.open_control(str(self.state / "control.db"),
                                         create=True)
        conn.close()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.upper().startswith("PYTHON")}

    def views(self, verb, *extra):
        return subprocess.run(
            [sys.executable, str(_REPO / "packages" / "arguspilot" / "views.py"),
             verb, "--state", str(self.state)] + list(extra),
            env=self.env, capture_output=True, text=True, timeout=WAIT)

    def test_views_name_a_broken_record_instead_of_traceback(self):
        (self.state / "authorized.json").write_text("{ not json",
                                                    encoding="utf-8")
        for verb, extra in (("status", ()), ("eta", ("--remaining", "1"))):
            done = self.views(verb, *extra)
            self.assertEqual(done.returncode, 1, verb + ": "
                             + (done.stderr or "")[-800:])
            self.assertNotIn("Traceback", done.stderr or "", verb)
            answer = last_json(done.stdout)
            self.assertEqual((answer or {}).get("code"), "schema_refused",
                             (verb, done.stdout[-600:]))


class Point(Fixture):
    """The S4 review's note: point() refuses a release its own store refuses."""

    def test_point_refuses_an_older_release_over_the_newer_store(self):
        self.upgraded()
        import install_release
        before = self.record()
        saved = os.environ.get("BVH_PATH_GOV")
        os.environ["BVH_PATH_GOV"] = str(type(self).gov)
        try:
            with self.assertRaises(install_release.InstallRefused) as caught:
                install_release.point(type(self).gov, type(self).rev1,
                                      state_root=self.state)
        finally:
            if saved is None:
                os.environ.pop("BVH_PATH_GOV", None)
            else:
                os.environ["BVH_PATH_GOV"] = saved
        self.assertEqual(caught.exception.code, "schema_refused",
                         caught.exception.detail)
        self.assertEqual(self.record(), before)


if __name__ == "__main__":
    unittest.main()
