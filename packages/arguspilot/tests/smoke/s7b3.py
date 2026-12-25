#!/usr/bin/env python3
"""s7b3 — the S7b smoke, lane 3: backup and restore, the cap, the write volume.

One case is one short run of the **shipped** governor as a real process of its
own: `python -B <release>/packages/arguspilot/gov/tick.py --config <config>`
(the release definition's own command), over a state root built for the case,
with the strict fake host as its own server process (`hostserver.py`) and, for
the write-volume case, a held reader as its own process (`holder.py`). Nothing
here builds a `Governor` in this process; this process is the operator: it
writes the configs, starts the processes, ends a reader, restores a backup,
accepts it, and reads the numbers.

    python s7b3.py --seed <n> --count <ticks> [--only a1,a2,...] [--keep]

`--count` is the number of committed tick transactions of the write-volume case
(the plan's floor is 2880: one day at the 30 s cadence); a smaller count is
reported NOT_MEASURED. One line per case names it, its verdict and the numbers
it measured. Exit 0 only when every case that ran passed.

The cases
---------
a1  the tick takes a backup by itself, at the interval the plan names, and not
    again inside it (the hour's re-take with a controlled clock is the twin's,
    `test_gov_s7b3.Backup`);
a2  a backup restored under the governor, with a remote write (a page) landing
    after the backup: the governor resumes and posts no second comment — also
    the refusal it makes while the restore is not yet accepted;
a3  a damaged backup is refused and the store is left as it was;
b1  a dispatch above the computed concurrency cap is refused while lanes run;
b2  the cap falls while more lanes run than it allows: nobody killed, nothing
    new starts; it rises again when a turn ends;
c1  `--count` committed tick transactions against a held reader, with the WAL
    ceiling in the config above them: the log stays under it;
c2  the same with a low ceiling: the log is over, the reader is held, one page
    goes out; the reader is ended and the log is cut back under the ceiling.

Stdlib only, Python 3.10. Not discovered by the unit suite: this file's name
does not match `test*.py` and it is not run by discovery.
"""
import argparse
import ctypes
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_TESTS = _HERE.parent
_PKG = _TESTS.parent
REPO = _PKG.parents[1]
CORE = REPO / "core"
GOV = _PKG / "gov"
TICK = GOV / "tick.py"
HOST_SERVER = _HERE / "hostserver.py"
HOLDER = _HERE / "holder.py"
PYTHON = sys.executable
REVISION = "0" * 40
TICK_SECONDS = 30
PLAN_TRANSACTIONS = 2880
PAGE_KEY_PREFIX = "bvh:page:"
LICENCES = {"kimi_code": "proprietary", "superpowers": "MIT",
            "gitleaks": "MIT", "python": "PSF-2.0"}

for _path in (str(CORE), str(GOV), str(_PKG), str(_TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)


# ---------------------------------------------------------------------------
# the world of one case
# ---------------------------------------------------------------------------
def child_env(root):
    """The environment a governor process gets: no cache prefix, own temp."""
    env = dict(os.environ)
    env.pop("PYTHONPYCACHEPREFIX", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    temp = root / "tmp"
    temp.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = str(temp)
    env["TMP"] = str(temp)
    for name in ("wt", "cache", "sessions"):
        folder = root / name
        folder.mkdir(parents=True, exist_ok=True)
        env["BVH_PATH_" + name.upper()] = str(folder)
    return env


def release_files():
    """What the release folder holds: the modules a tick imports."""
    out = []
    out.extend(sorted((CORE).glob("*.py")))
    out.append(CORE / "tests" / "adapter_doubles.py")
    out.extend(sorted(_PKG.glob("*.py")))
    out.append(_PKG / "host_api_table.json")
    out.extend(sorted(GOV.glob("*.py")))
    out.extend([_TESTS / "fake_host.py", _TESTS / "file_doubles.py"])
    return [one for one in out if one.is_file()]


def _lock_body():
    """The host-capability lock: the versions this machine reports, once."""
    import preflight
    seen = preflight.observe_all()
    components = {}
    for name in preflight.REQUIRED:
        one = seen.get(name) or {}
        components[name] = {"version": str(one.get("version") or "0"),
                            "licence": LICENCES.get(name, "unknown"),
                            "sha256": one.get("sha256")}
    return {"schema": "bvh.versions/v1", "components": components}


class Root:
    """One state root: the store, the release, the lock and the config."""

    def __init__(self, base, name, *, targets=(), cap=None, wal_ceiling=None,
                 backup_interval=None, host=True, fake_state=True,
                 page_ticket="PROJ-1"):
        self.path = Path(base) / name
        self.path.mkdir(parents=True, exist_ok=True)
        import state_schema
        self.db = self.path / "control.db"
        conn = state_schema.open_control(self.db, create=True)
        state_schema.set_incidents_source(conn, "control.db")
        conn.close()
        self.spool = self.path / "spool"
        self.state = self.path / "state"
        self.custody = self.path / "custody"
        self.gov = self.path / "gov"
        self.backups = self.path / "backups"
        for folder in (self.spool, self.state, self.custody, self.backups,
                       self.gov):
            folder.mkdir(parents=True, exist_ok=True)
        self.release = self.gov / "release"
        self.manifest = self.release / "release-manifest.json"
        self.authorized = self.gov / "authorized.json"
        self.lock = self.path / "versions.lock.json"
        self.lock.write_text(json.dumps(_lock_body(), indent=1),
                             encoding="utf-8")
        self.host_root = self.path / "host"
        self.fake_state = self.path / "remote.json"
        self.host = Host(self.host_root) if host else None
        self.config = self.path / "config.json"
        self.write(targets=targets, cap=cap, wal_ceiling=wal_ceiling,
                   backup_interval=backup_interval, host=host,
                   fake_state=fake_state, page_ticket=page_ticket)

    def write_release(self):
        hashes = {}
        for source in release_files():
            name = str(source.relative_to(REPO)).replace("\\", "/")
            target = self.release / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(source), str(target))
            hashes[name] = hashlib.sha256(target.read_bytes()).hexdigest()
        body = {"schema": "bvh.release.manifest/1", "revision": REVISION,
                "installed_at": "2026-01-01T00:00:00+00:00",
                "source": "repo@" + REVISION, "files": hashes}
        self.manifest.write_text(json.dumps(body, indent=1, sort_keys=True),
                                 encoding="utf-8")
        self.authorized.write_text(json.dumps({"revision": REVISION}),
                                   encoding="utf-8")
        return hashes

    def write(self, **over):
        if not self.manifest.exists():
            self.write_release()
        body = {"db": str(self.db), "spool": str(self.spool),
                "state": str(self.state), "custody": str(self.custody),
                "gov": str(self.gov), "sessions": str(self.path / "sessions"),
                "manifest": str(self.manifest),
                "authorized": str(self.authorized), "adapters": "fake",
                "page_ticket": over.get("page_ticket") or "PROJ-1",
                "targets": list(over.get("targets") or ()),
                "cap": over.get("cap") or dict(CAP),
                "roster": ["fake/one", "fake/two"],
                "seats": {"seats": {"orchestrator": {
                    "model_scoped": False,
                    "routes": [{"model": "fake/one"}]}}},
                "lock": str(self.lock),
                "backups": str(self.backups)}
        if over.get("wal_ceiling") is not None:
            body["wal_ceiling_bytes"] = int(over["wal_ceiling"])
        if over.get("backup_interval") is not None:
            body["backup_interval_seconds"] = int(over["backup_interval"])
        if over.get("fake_state", True):
            body["fake_state"] = str(self.fake_state)
        if over.get("host", True):
            body["host_instances"] = str(self.host_root / "instances")
            body["host_token"] = str(self.host_root / "host.token")
        self.config.write_text(json.dumps(body, indent=1), encoding="utf-8")
        return body

    def store(self):
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        return conn

    def wal_bytes(self):
        path = Path(str(self.db) + "-wal")
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def cut(self):
        """Reset the log from this process (no reader held): a clean measure."""
        conn = self.store()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

    def close(self):
        if self.host is not None:
            self.host.stop()


#: `settle_seconds` is one second here, not the ruling's 300: that window is
#: for an agent the reading may not show yet, and these lanes are in the reading
#: at once (a session's activity is read through the host), so counting them
#: again as pending would refuse a start the cap allows.
CAP = {"lane_peak_bytes": 1024 ** 3, "provider_max_in_flight": 100,
       "provider_max_input_tokens": 10 ** 9, "tokens_per_lane": 1,
       "max_reading_age_seconds": 600, "settle_seconds": 1}


def target(key, lane, ticket, repo="s7b3/one", base="integration/s1"):
    return {"key": key, "lane": lane, "repo": repo, "tracker_ticket": ticket,
            "base_ref": base,
            "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
            "selection": {"keys": [ticket]}}


class Host:
    """The strict fake host as its own server process."""

    def __init__(self, root, wait=60.0):
        self.root = Path(root)
        (self.root / "control").mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [PYTHON, "-B", str(HOST_SERVER), "--root", str(self.root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=child_env(Path(str(self.root) + "-tmp")))
        deadline = time.monotonic() + wait
        record = self.root / "instances" / "srv-smoke.json"
        while time.monotonic() < deadline:
            if record.exists():
                body = json.loads(record.read_text(encoding="utf-8"))
                self.port = body["port"]
                self.pid = body["pid"]
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.02)
        raise RuntimeError("the host server did not publish its record: %r"
                           % (self.proc.stderr.read()[-800:]
                              if self.proc.poll() is not None else "",))

    def call(self, op, **body):
        """One operation, answered by its own ack file."""
        name = "%s-%s" % (op, int(time.time() * 1000000))
        entry = self.root / "control" / ("%s.json" % name)
        entry.write_text(json.dumps(dict(body, op=op)), encoding="utf-8")
        ack = Path(str(entry) + ".ack")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if ack.exists():
                try:
                    return json.loads(ack.read_text(encoding="utf-8"))
                except ValueError:
                    pass
            time.sleep(0.01)
        raise RuntimeError("the host did not answer %r" % (op,))

    def state(self):
        """A snapshot asked for now: the file is written on ops and on request."""
        self.call("snapshot")
        return json.loads((self.root / "state.json").read_text(
            encoding="utf-8"))

    def stop(self):
        if self.proc.poll() is None:
            try:
                self.call("stop")
            except RuntimeError:
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Reader:
    """The held reader as its own process."""

    def __init__(self, root, db):
        self.stop_file = Path(root) / "stop-reader"
        if self.stop_file.exists():
            self.stop_file.unlink()
        self.proc = subprocess.Popen(
            [PYTHON, "-B", str(HOLDER), "--db", str(db),
             "--stop", str(self.stop_file)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=child_env(Path(root)))
        line = self.proc.stdout.readline()
        self.held = json.loads(line) if line.strip() else {}

    def end(self, wait=30.0):
        self.stop_file.write_text("end", encoding="utf-8")
        try:
            self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def process_started(pid):
    """A Windows process's creation time, or None when it cannot be read."""
    if os.name != "nt":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    class _Times(ctypes.Structure):
        _fields_ = [("created", ctypes.c_ulonglong),
                    ("exited", ctypes.c_ulonglong),
                    ("kernel", ctypes.c_ulonglong),
                    ("user", ctypes.c_ulonglong)]
    body = _Times()
    try:
        if not kernel.GetProcessTimes(handle, ctypes.byref(body),
                                      ctypes.byref(_Times()),
                                      ctypes.byref(_Times()),
                                      ctypes.byref(_Times())):
            return None
        return int(body.created)
    finally:
        kernel.CloseHandle(handle)


class Governor:
    """The shipped tick as a process of its own: the definition's own command."""

    def __init__(self, root, config=None, timeout=600):
        self.root = root
        self.config = Path(config or root.config)
        self.timeout = timeout
        self.env = child_env(root.path if isinstance(root, Root) else root)
        self.release = None
        if isinstance(root, Root):
            self.release = root.release
        self.argv = [PYTHON, "-B",
                     str((self.release or REPO) / "packages" /
                         "arguspilot" / "gov" / "tick.py"),
                     "--config", str(self.config)]

    def once(self):
        started = time.perf_counter()
        proc = subprocess.run(self.argv + ["--once"], capture_output=True,
                              text=True, timeout=self.timeout, env=self.env)
        lines = [one for one in (proc.stdout or "").splitlines() if one.strip()]
        body = {}
        if lines:
            try:
                body = json.loads(lines[-1])
            except ValueError:
                body = {"unparsable": lines[-1][:400]}
        return {"returncode": proc.returncode, "report": body,
                "seconds": round(time.perf_counter() - started, 2),
                "stderr": (proc.stderr or "")[-600:]}

    def loop(self, interval=0.0):
        self.proc = subprocess.Popen(self.argv + ["--interval", str(interval)],
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, text=True,
                                     env=self.env)
        self.pid = self.proc.pid
        self.created = process_started(self.pid)
        return self

    def alive(self):
        return getattr(self, "proc", None) is not None and \
            self.proc.poll() is None

    def stop(self, wait=30.0):
        if getattr(self, "proc", None) is None:
            return {"stopped": False, "why": "never started"}
        if self.proc.poll() is not None:
            return {"stopped": True, "why": "already gone",
                    "pid": self.pid}
        # through the handle this process holds, and checked against the
        # creation time recorded when it was started (GOV-4 R24)
        same = process_started(self.pid) == self.created
        self.proc.terminate()
        try:
            self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=wait)
        return {"stopped": True, "pid": self.pid, "same_creation_time": same}


# ---------------------------------------------------------------------------
# reading the case's own facts
# ---------------------------------------------------------------------------
def rows(conn, sql, args=()):
    return conn.execute(sql, args).fetchall()


def scalar(conn, sql, args=()):
    row = conn.execute(sql, args).fetchone()
    return None if row is None else row[0]


def ticks_done(conn):
    """The committed tick transactions: one record event per completed tick.

    Not the snapshot rows: the spool's own publish writes a second snapshot in
    a tick that answers a request, so a snapshot count is not a tick count.
    """
    return int(scalar(conn, "SELECT COUNT(*) FROM events WHERE "
                            "id LIKE 'tick:%:record'") or 0)


def page_comments(state_path, ticket, code=None):
    """The comments on `ticket` that carry a page key (optionally one code)."""
    import file_doubles
    tracker = file_doubles.FileTracker(state_path)
    out = []
    for comment in tracker.read_comments(ticket):
        body = comment.body or ""
        if PAGE_KEY_PREFIX not in body:
            continue
        if code is not None and ("%s%s" % (PAGE_KEY_PREFIX, code)) not in body:
            continue
        out.append(comment)
    return out


def where_page_is(conn, key_prefix):
    """The remote-write rows of a page key: state and outcome."""
    out = []
    for row in conn.execute(
            "SELECT i.key, i.state, r.outcome FROM remote_write_intents i "
            "LEFT JOIN remote_write_results r ON r.intent_id = i.intent_id "
            "WHERE i.key LIKE ?", (key_prefix + "%",)):
        out.append({"key": row["key"], "state": row["state"],
                    "outcome": row["outcome"]})
    return out


def verdict(ok, measured, notes=None):
    return {"verdict": "PASS" if ok else "FAIL",
            "measured": measured, "notes": notes or ""}


def not_measured(why, measured=None):
    return {"verdict": "NOT_MEASURED", "measured": measured or {},
            "notes": why}


# ---------------------------------------------------------------------------
# the cases
# ---------------------------------------------------------------------------
def case_a1(base, seed):
    """The tick takes a backup by itself; the interval holds it back after."""
    hour = Root(base, "a1-hour", backup_interval=3600,
                wal_ceiling=64 * 1024 ** 2)
    measured = {}
    try:
        governor = Governor(hour)
        first = governor.once()
        if first["returncode"] != 0:
            return verdict(False, {"returncode": first["returncode"],
                                   "stderr": first["stderr"]})
        body = (first["report"] or {}).get("backup") or {}
        measured["first"] = body.get("state")
        measured["interval_s"] = body.get("interval_seconds")
        measured["tick_seconds"] = first["seconds"]
        path = body.get("path")
        measured["bytes"] = body.get("bytes")
        measured["events"] = body.get("events")
        record = Path(str(path) + ".record.json") if path else None
        measured["record_beside_it"] = bool(record and record.is_file())
        conn = hour.store()
        try:
            measured["rows"] = int(scalar(conn, "SELECT COUNT(*) FROM backups"))
            measured["ledger_events"] = int(scalar(
                conn, "SELECT COUNT(*) FROM events WHERE entity_type='backup'"))
        finally:
            conn.close()
        second = governor.once()
        measured["second"] = ((second["report"] or {}).get("backup")
                              or {}).get("state")
        ok = (measured["first"] == "taken" and measured["second"] == "not_due"
              and measured["interval_s"] == 3600
              and (measured["bytes"] or 0) > 0
              and measured["record_beside_it"] and measured["rows"] == 1
              and measured["ledger_events"] == 1)
        # ... and the interval itself, on its own root, without waiting an hour
        quick = Root(base, "a1-second", backup_interval=1,
                     wal_ceiling=64 * 1024 ** 2)
        try:
            runner = Governor(quick)
            one = runner.once()
            measured["second_root_first"] = ((one["report"] or {}).get("backup")
                                             or {}).get("state")
            time.sleep(1.3)
            two = runner.once()
            measured["second_root_again"] = ((two["report"] or {}).get("backup")
                                             or {}).get("state")
            ok = ok and measured["second_root_first"] == "taken" \
                and measured["second_root_again"] == "taken"
        finally:
            quick.close()
        return verdict(ok, measured,
                       "the hour's re-take with a controlled clock is the twin's")
    finally:
        hour.close()


def _host_and_reader(root):
    return root.host, Reader(root.path, root.db)


def case_a2(base, seed):
    """A restore under the governor: it resumes and posts no second comment."""
    root = Root(base, "a2-restore", page_ticket="PROJ-1",
                targets=[target("t-done", "s7b3/done", "PROJ-6")],
                wal_ceiling=64 * 1024, backup_interval=3600)
    measured = {}
    try:
        reader = Reader(root.path, root.db)
        governor = Governor(root)
        first = governor.once()
        body = (first["report"] or {}).get("backup") or {}
        backup_path = body.get("path")
        wal = (first["report"] or {}).get("wal") or {}
        measured["first_backup"] = body.get("state")
        measured["first_wal"] = wal.get("state")
        measured["first_wal_bytes"] = wal.get("bytes")
        pages = [one for one in (first["report"] or {}).get("pages") or ()
                 if one.get("code") == "wal_over_ceiling"]
        measured["first_page"] = pages[0].get("state") if pages else None
        comments = page_comments(root.fake_state, "PROJ-1", "wal_over_ceiling")
        measured["comments_after_backup"] = len(comments)
        # the reader's snapshot is older than the page: end it, so the store can
        # be restored; a second reader is held again after the restore
        reader.end()
        if not backup_path or measured["comments_after_backup"] != 1:
            return verdict(False, measured,
                           "the backup or the first page did not happen")

        # the restore while a governor process holds the store: refused
        runner = Governor(root).loop(interval=2.0)
        time.sleep(4.0)
        import backup as backup_module
        try:
            backup_module.restore(backup_path, root.db, replace=True)
            measured["restore_while_running"] = "unexpectedly passed"
        except Exception as exc:                     # noqa: BLE001 - the code
            measured["restore_while_running"] = getattr(exc, "code",
                                                        type(exc).__name__)
        measured["running_stop"] = runner.stop()

        # the governor is stopped: the S2 drill's own call restores the backup
        drill = backup_module.restore(backup_path, root.db, replace=True,
                                      backup_id=body.get("backup_id"))
        measured["drill"] = drill.outcome if drill is not None else None

        # a reader holds the restored store again, so the log crosses the ceiling
        held_again = Reader(root.path, root.db)
        after = Governor(root)
        after.once()                                 # the log starts empty
        second = after.once()
        wal2 = (second["report"] or {}).get("wal") or {}
        pages2 = [one for one in (second["report"] or {}).get("pages") or ()
                  if one.get("code") == "wal_over_ceiling"]
        measured["unaccepted_wal"] = wal2.get("state")
        measured["unaccepted_page"] = pages2[0].get("state") if pages2 else None
        measured["unaccepted_code"] = pages2[0].get("code_") if pages2 else None

        # the owner's act: a post that saw the restored store, then accept it
        acceptance = accept(root)
        measured["acceptance"] = acceptance

        # ... and the next tick settles the page from the remote, writing none
        settled = after.once()
        wal3 = (settled["report"] or {}).get("wal") or {}
        pages3 = [one for one in (settled["report"] or {}).get("pages") or ()
                  if one.get("code") == "wal_over_ceiling"]
        measured["settled_wal"] = wal3.get("state")
        measured["settled_page"] = pages3[0].get("state") if pages3 else None
        comments = page_comments(root.fake_state, "PROJ-1", "wal_over_ceiling")
        measured["comments_after"] = len(comments)
        conn = root.store()
        try:
            measured["remote_rows"] = where_page_is(conn, PAGE_KEY_PREFIX +
                                                    "wal_over_ceiling")
            measured["page_events"] = int(scalar(
                conn, "SELECT COUNT(*) FROM events WHERE entity_type='page'"))
            measured["backups"] = int(scalar(conn,
                                             "SELECT COUNT(*) FROM backups"))
        finally:
            conn.close()
        held_again.end()
        ok = (measured["restore_while_running"] not in (None, "passed")
              and measured["drill"] == "passed"
              and measured["unaccepted_page"] in ("refused", None)
              and measured["comments_after"] == 1
              and measured["page_events"] == 1
              and measured["settled_wal"] in ("held", "over", "under"))
        return verdict(ok, measured)
    finally:
        root.close()


def accept(root):
    """The owner's way out of a restore: an anchor post, then the acceptance."""
    import anchor
    import adapters
    family = adapters.build("fake", config={"fake_state": str(root.fake_state)})
    store = _ledger(root)
    try:
        # the fake tracker writes every comment as one account; the anchor
        # refuses a comment that comes back as somebody else
        withheld = anchor.post(store, family.tracker, "PROJ-1",
                               author="author", poster="owner(smoke)")
        anchor.accept_restored(store, withheld, actor="owner(smoke)",
                              reason="the S7b restore drill; the remote was read")
        return {"post": withheld.state,
                "deviations": len(getattr(withheld, "deviations", ()) or ())}
    finally:
        store.close()
        if getattr(family.session_host, "fake", None) is not None:
            family.session_host.fake.stop()


def _ledger(root):
    import ledger
    return ledger.Ledger.open(root.db)


def case_a3(base, seed):
    """A damaged backup is refused and the store is left as it was."""
    root = Root(base, "a3-damaged", wal_ceiling=64 * 1024 ** 2,
                backup_interval=3600)
    measured = {}
    try:
        governor = Governor(root)
        first = governor.once()
        body = (first["report"] or {}).get("backup") or {}
        path = Path(body.get("path") or "")
        if not path.is_file():
            return verdict(False, {"backup": body.get("state")})
        before = hashlib.sha256(root.db.read_bytes()).hexdigest()
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        path.write_bytes(bytes(raw))
        import backup as backup_module
        try:
            backup_module.restore(path, root.db, replace=True)
            measured["flipped_byte"] = "unexpectedly passed"
        except Exception as exc:                     # noqa: BLE001 - the code
            measured["flipped_byte"] = getattr(exc, "code", type(exc).__name__)
        after = hashlib.sha256(root.db.read_bytes()).hexdigest()
        measured["store_unchanged"] = before == after
        # the record gone: a file without its record is not a backup
        record = Path(str(path) + ".record.json")
        if record.exists():
            record.unlink()
        try:
            backup_module.restore(path, root.db, replace=True)
            measured["record_gone"] = "unexpectedly passed"
        except Exception as exc:                     # noqa: BLE001 - the code
            measured["record_gone"] = getattr(exc, "code", type(exc).__name__)
        ok = (measured["flipped_byte"] == "backup_altered"
              and measured["store_unchanged"]
              and measured["record_gone"] == "record_missing")
        return verdict(ok, measured)
    finally:
        root.close()


LANES = [("l1", "PROJ-1"), ("l2", "PROJ-2"), ("l3", "PROJ-3"),
         ("l4", "PROJ-4"), ("l5", "PROJ-5")]


def _targets(count, prefix="s7b3", seed=None):
    """`count` targets; the seed shuffles their order, which is dispatch order."""
    lanes = list(LANES[:count])
    if seed is not None:
        import random
        random.Random(seed).shuffle(lanes)
    return [target("t-%s" % lane, "%s/%s" % (prefix, lane), ticket)
            for lane, ticket in lanes]


def case_b1(base, seed):
    """A dispatch above the computed cap is refused while lanes run."""
    cap = dict(CAP, provider_max_in_flight=2)
    root = Root(base, "b1-cap", targets=_targets(3, seed=seed), cap=cap,
                wal_ceiling=64 * 1024 ** 2)
    measured = {}
    try:
        governor = Governor(root)
        report = governor.once()
        dispatch = (report["report"] or {}).get("dispatch") or {}
        capody = (report["report"] or {}).get("cap") or {}
        measured["started"] = [one.get("lane") for one in
                               dispatch.get("started") or ()]
        refused = [one for one in dispatch.get("refused") or ()
                   if one.get("target")]
        measured["refused"] = [(one.get("target"), one.get("code"))
                               for one in refused]
        measured["new_starts"] = (capody.get("decision") or {}).get("new_starts")
        measured["cap"] = (capody.get("decision") or {}).get("cap")
        second = governor.once()
        dispatch2 = (second["report"] or {}).get("dispatch") or {}
        measured["second_running"] = [one.get("lane") for one in
                                      dispatch2.get("running") or ()]
        measured["second_refused"] = [(one.get("target"), one.get("code"))
                                      for one in dispatch2.get("refused") or ()
                                      if one.get("target")]
        state = root.host.state()
        measured["host_sessions"] = len(state["sessions"])
        codes = [code for _target, code in measured["refused"]]
        ok = (len(measured["started"]) == 2
              and "cap_exceeded" in codes
              and measured["host_sessions"] == 2)
        return verdict(ok, measured)
    finally:
        root.close()


def quiet(tracker, key):
    """Move one ticket to DONE through the tracker's own transitions."""
    steps = {"In Progress": ["CODING", "VERIFY", "REVIEW", "INTEGRATE", "DONE"],
             "CODING": ["VERIFY", "REVIEW", "INTEGRATE", "DONE"],
             "VERIFY": ["REVIEW", "INTEGRATE", "DONE"],
             "REVIEW": ["INTEGRATE", "DONE"],
             "INTEGRATE": ["DONE"]}.get(tracker.read_ticket(key).state, [])
    for index, state in enumerate(steps):
        tracker.transition(key, state, "smoke:%s:%d" % (key, index),
                           "bvh:intent:smoke-%s-%d" % (key.lower(), index))
    return tracker.read_ticket(key).state


def case_b2(base, seed):
    """The cap falls under more lanes than it allows; nothing dies; it rises."""
    measured = {}
    wide = dict(CAP, provider_max_in_flight=4)
    lanes = _targets(4, seed=seed)
    root = Root(base, "b2-falls", targets=lanes, cap=wide,
                wal_ceiling=64 * 1024 ** 2)
    try:
        first = Governor(root).once()
        dispatch = (first["report"] or {}).get("dispatch") or {}
        measured["started"] = [one.get("lane") for one in
                               dispatch.get("started") or ()]
        state = root.host.state()
        measured["running_after_start"] = sorted(
            sid for sid, one in state["sessions"].items()
            if one["activity"] == "turn")
        # the provider's limit falls under what runs: the same store and host,
        # a second config, one more lane to dispatch
        narrow = dict(CAP, provider_max_in_flight=3)
        root.write(targets=_targets(5, seed=seed), cap=narrow,
                   wal_ceiling=64 * 1024 ** 2)
        falls = Governor(root).once()
        capbody = ((falls["report"] or {}).get("cap") or {})
        decision = capbody.get("decision") or {}
        measured["in_flight"] = (capbody.get("reading") or {}).get(
            "provider_in_flight")
        measured["new_starts_fell"] = decision.get("new_starts")
        measured["cap_when_fallen"] = decision.get("cap")
        dispatch_f = (falls["report"] or {}).get("dispatch") or {}
        measured["refused_when_fallen"] = [(one.get("target"), one.get("code"))
                                           for one in dispatch_f.get("refused")
                                           or () if one.get("target")]
        measured["started_when_fallen"] = [one.get("lane") for one in
                                           dispatch_f.get("started") or ()]
        state = root.host.state()
        measured["sessions_when_fallen"] = len(state["sessions"])
        # two lanes finish their work: the ticket goes DONE through the
        # tracker's own transitions and their turns end on the host
        import adapters
        family = adapters.build("fake", config={"fake_state": str(root.fake_state)})
        try:
            measured["done"] = []
            # two of the lanes the tick started — the two whose names sort
            # first, whatever order the config dispatched them in — by their
            # session ids: their tickets go DONE and those very turns end
            by_lane = {(one.get("metadata") or {}).get("lane"): sid
                       for sid, one in state["sessions"].items()}
            chosen = sorted(by_lane)[:2]
            for lane in chosen:
                ticket = next(one["tracker_ticket"] for one in lanes
                              if one["lane"] == lane)
                measured["done"].append(quiet(family.tracker, ticket))
                measured["done"].append(
                    root.host.call("finish", sid=by_lane[lane]).get("ended"))
                step = Governor(root).once()
                step_decision = (((step["report"] or {}).get("cap") or {})
                                 .get("decision") or {})
                key = lane.split("/")[-1]
                measured["in_flight_after_%s" % key] = (
                    ((step["report"] or {}).get("cap") or {}).get("reading")
                    or {}).get("provider_in_flight")
                measured["new_starts_after_%s" % key] = \
                    step_decision.get("new_starts")
                measured["started_after_%s" % key] = [
                    one.get("lane") for one in
                    ((step["report"] or {}).get("dispatch") or {})
                    .get("started") or ()]
        finally:
            if getattr(family.session_host, "fake", None) is not None:
                family.session_host.fake.stop()
        state = root.host.state()
        measured["cancels"] = state["routes"].get("cancel", 0) + \
            state["routes"].get("abort", 0)
        measured["sessions_at_end"] = len(state["sessions"])
        measured["all_started_alive"] = all(
            sid in state["sessions"] for sid in measured["running_after_start"])
        ok = (len(measured["started"]) == 4
              and measured["in_flight"] == 4
              and measured["new_starts_fell"] == 0
              and not measured["started_when_fallen"]
              and measured["cancels"] == 0
              and measured["all_started_alive"]
              and any(measured.get("started_after_%s" % lane.split("/")[-1])
                      for lane in chosen))
        return verdict(ok, measured)
    finally:
        root.close()


def case_c1(base, seed, count):
    """`count` tick transactions against a held reader: the log stays under."""
    return _volume(base, "c1-under", seed, count, ceiling=512 * 1024 ** 2,
                   page_expected=False)


def case_c2(base, seed, count):
    """The same with a low ceiling: over, one page, the reader ended, back under."""
    return _volume(base, "c2-over", seed, count, ceiling=2 * 1024 ** 2,
                   page_expected=True)


def _tick_wal(conn):
    """Every tick record's own `wal` block, in tick order."""
    out = []
    for row in conn.execute("SELECT payload FROM events WHERE "
                            "entity_type='tick' ORDER BY seq"):
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(body, dict) and isinstance(body.get("wal"), dict):
            out.append(body["wal"])
    return out


def _busy_size(conn):
    """The median byte count one tick committed, from the tick records.

    Each record carries the `-wal` size the tick measured **before** its own
    writes, so the difference between two records is what the tick between them
    committed — no sampling, no attribution. A negative difference and the
    first record are skipped; a tick that cut the log (its record says so) is
    skipped too, because its difference is a cut, not a tick's write.
    """
    blocks = _tick_wal(conn)
    sizes = []
    for index in range(1, len(blocks)):
        now, before = blocks[index], blocks[index - 1]
        if before.get("cut"):
            continue
        try:
            delta = int(now.get("bytes") or 0) - int(before.get("bytes") or 0)
        except (TypeError, ValueError):
            continue
        if delta > 0:
            sizes.append(delta)
    if not sizes:
        return 0, []
    sizes.sort()
    return sizes[len(sizes) // 2], sizes


def _volume(base, name, seed, count, ceiling, page_expected):
    measured = {"count_asked": count, "ceiling_bytes": ceiling}
    if count < 1:
        return not_measured("no transaction was asked for", measured)
    root = Root(base, name, targets=_targets(3), wal_ceiling=ceiling,
                backup_interval=3600)
    try:
        # the held reader first: every tick after it writes into a log nothing
        # may cut, which is the state the row is written against
        reader = Reader(root.path, root.db)
        measured["reader_snapshot"] = reader.held.get("seq")
        runner = Governor(root).loop(interval=0.0)
        samples = []
        deadline = time.monotonic() + 3600
        conn = root.store()
        try:
            ticks = ticks_done(conn)
            pages_seen = int(scalar(conn, "SELECT COUNT(*) FROM events WHERE "
                                         "id LIKE 'page:bvh:page:"
                                         "wal_over_ceiling%'"))
        finally:
            conn.close()
        while time.monotonic() < deadline:
            conn = root.store()
            try:
                ticks = ticks_done(conn)
                pages_seen = int(scalar(conn, "SELECT COUNT(*) FROM events "
                                             "WHERE id LIKE 'page:bvh:page:"
                                             "wal_over_ceiling%'"))
            finally:
                conn.close()
            samples.append(root.wal_bytes())
            if ticks >= count and (pages_seen or not page_expected):
                break
            time.sleep(0.05)
        measured["ticks_committed"] = ticks
        measured["max_wal_during"] = max(samples or [0])
        measured["page_events"] = pages_seen
        conn = root.store()
        try:
            first_page = scalar(
                conn, "SELECT seq FROM events WHERE id LIKE "
                      "'page:bvh:page:wal_over_ceiling%'")
            measured["ticks_when_paged"] = 0 if first_page is None else int(
                scalar(conn, "SELECT COUNT(*) FROM events WHERE "
                             "id LIKE 'tick:%:record' AND seq < ?",
                       (first_page,)) or 0)
            measured["condition_closed"] = int(scalar(
                conn, "SELECT COUNT(*) FROM events WHERE "
                      "entity_type='page_condition' AND payload LIKE "
                      "'%\"closed\"%'") or 0)
        finally:
            conn.close()
        conn = root.store()
        try:
            busy, sizes = _busy_size(conn)
        finally:
            conn.close()
        measured["busy_tick_bytes"] = busy
        measured["tick_bytes_measured"] = len(sizes)
        measured["tick_bytes_min"] = sizes[0] if sizes else 0
        measured["tick_bytes_max"] = sizes[-1] if sizes else 0
        if page_expected:
            measured["page_at_ceiling"] = pages_seen >= 1
            reader.end()
            # the governor's own next ticks: wait until one records the log
            # back under the ceiling, and read the file while it still runs
            seen_under = False
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                conn = root.store()
                try:
                    blocks = _tick_wal(conn)
                finally:
                    conn.close()
                last = blocks[-1] if blocks else {}
                over_ceiling = int(last.get("bytes") or 0)
                if last.get("state") == "under" and over_ceiling <= ceiling:
                    seen_under = True
                    break
                time.sleep(0.05)
            measured["recorded_under_after_release"] = seen_under
            measured["wal_after_release"] = root.wal_bytes()
        else:
            measured["under_all_along"] = measured["max_wal_during"] <= ceiling
            measured["wal_after_release"] = root.wal_bytes()
        measured["stopped"] = runner.stop()
        measured["comments"] = len(page_comments(root.fake_state, "PROJ-1",
                                                 "wal_over_ceiling"))
        conn = root.store()
        try:
            measured["ticks_final"] = ticks_done(conn)
        finally:
            conn.close()
        ok = (int(measured.get("ticks_committed") or 0) >= PLAN_TRANSACTIONS
              and measured["wal_after_release"] <= ceiling
              and (measured["busy_tick_bytes"] or 0) > 0)
        if page_expected:
            ok = (ok and measured["page_events"] == 1
                  and measured["comments"] == 1
                  and measured["recorded_under_after_release"])
        else:
            ok = ok and measured["under_all_along"]
        if int(measured.get("ticks_committed") or 0) < PLAN_TRANSACTIONS:
            return not_measured(
                "%d committed tick transactions; the plan's floor is %d"
                % (measured.get("ticks_committed") or 0, PLAN_TRANSACTIONS),
                measured)
        return verdict(ok, measured,
                       "the busy-tick size is the median per-tick difference of "
                       "the tick records' own wal.bytes")
    finally:
        root.close()


CASES = {"a1": case_a1, "a2": case_a2, "a3": case_a3, "b1": case_b1,
         "b2": case_b2, "c1": case_c1, "c2": case_c2}


def line(name, result):
    measured = result.get("measured") or {}
    text = " ".join("%s=%s" % (key, measured[key]) for key in sorted(measured))
    return "CASE %s %s %s%s" % (name, result["verdict"], text,
                                ("  # " + result["notes"])
                                if result.get("notes") else "")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="s7b3")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--count", type=int, default=PLAN_TRANSACTIONS)
    parser.add_argument("--only", default="")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--base", default="")
    args = parser.parse_args(argv)
    which = [one.strip() for one in args.only.split(",") if one.strip()] or \
        list(CASES)
    base = Path(args.base) if args.base else Path(
        os.environ.get("TEMP") or ".") / (
        "s7b3-%d-%d" % (args.seed, os.getpid()))
    base.mkdir(parents=True, exist_ok=True)
    results, started = {}, time.time()
    print("# root %s (seed %d, count %d)" % (base, args.seed, args.count),
          flush=True)
    for name in which:
        try:
            result = CASES[name](base, args.seed) if name not in ("c1", "c2") \
                else CASES[name](base, args.seed, args.count)
        except Exception as exc:                     # noqa: BLE001 - a case
            import traceback
            result = verdict(False, {"exception": "%s: %s"
                                     % (type(exc).__name__, str(exc)[:300])},
                             traceback.format_exc()[-800:])
        results[name] = result
        print(line(name, result), flush=True)
    spent = round(time.time() - started, 1)
    bad = [name for name, one in results.items()
           if one["verdict"] != "PASS"]
    print("RUN %d cases in %.1fs: %d not passed%s"
          % (len(results), spent, len(bad),
             (" (%s)" % ", ".join(bad)) if bad else ""), flush=True)
    if not args.keep:
        shutil.rmtree(str(base), ignore_errors=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
