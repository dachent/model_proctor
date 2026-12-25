"""gov_kit — the governor's tests' one root and its shipped start-up path.

Every test builds a temporary governor root (store, spool, state, custody, one
release folder and its manifest, the authorized revision) and starts the
governor **the way it ships**: `tick.Governor(config)` with the `fake` adapter
family from `gov/adapters.py` and the default clock. Nothing here injects a clock
or an adapter the production path does not use; a test that needs another time
calls `governor.now(at)`.

`os.environ` and the cwd are saved and restored, and the root is removed.
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PKG = _HERE.parent
REPO = PKG.parents[1]
CORE = REPO / "core"
GOV = PKG / "gov"
CORE_TESTS = CORE / "tests"
for _path in (CORE, GOV, PKG, _HERE, CORE_TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import quota  # noqa: E402
import state_schema  # noqa: E402
import tick  # noqa: E402

REVISION = "1c011f4fb183807f7821a0062c615c448f308283"
CAP = {"lane_peak_bytes": 1024 ** 3, "provider_max_in_flight": 100,
       "provider_max_input_tokens": 10 ** 9, "tokens_per_lane": 1,
       "max_reading_age_seconds": 600}
TARGET = {"key": "t-1", "lane": "s7a/lane-a", "repo": "example/assignment",
          "tracker_ticket": adapter_doubles.TICKET,
          "base_ref": adapter_doubles.BASE_REF,
          "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
          "selection": {"keys": [adapter_doubles.TICKET]}}

#: The governor pauses at 50 GB of free disk, so a machine with less (a CI runner)
#: would start nothing in any test. The tick still takes its own reading; only the
#: machine's room is the kit's.
ROOM = {"free_bytes": quota.DISK_FLOOR + 50 * quota.WORKTREE_LEASE_BYTES,
        "ram_bytes": 64 * 1024 ** 3}


def _give_room():
    measured = tick.reading_now

    def reading_now(*args, **kwargs):
        return dict(measured(*args, **kwargs), **ROOM)

    tick.reading_now = reading_now


_give_room()


def force_remove(path):
    for _attempt in range(5):
        try:
            shutil.rmtree(str(path), ignore_errors=False)
            return
        except OSError:
            time.sleep(0.1)
    shutil.rmtree(str(path), ignore_errors=True)


class Roots:
    """One temporary governor root and the configuration that names it."""

    def __init__(self, revision=REVISION, files=None, authorized=None):
        self.tmp = Path(tempfile.mkdtemp(prefix="gov-test-"))
        self.db = self.tmp / "control.db"
        self.spool = self.tmp / "spool"
        self.state = self.tmp / "state"
        self.custody = self.tmp / "custody"
        self.gov = self.tmp / "gov"
        self.sessions = self.tmp / "sessions"
        self.release = self.gov / "release"
        for folder in (self.spool, self.state, self.custody, self.sessions,
                       self.release):
            folder.mkdir(parents=True, exist_ok=True)
        self.manifest = self.release / "release-manifest.json"
        self.authorized_path = self.gov / "authorized.json"
        self.files = dict(files if files is not None
                          else {"gov/tick.py": "the tick\n"})
        self.revision = revision
        self.write_release(self.revision, self.files)
        self.authorize(self.revision if authorized is None else authorized)

    def write_release(self, revision, files):
        import hashlib
        for name in list(self.files):
            if name not in files and (self.release / name).is_file():
                (self.release / name).unlink()
        hashes = {}
        for name, text in files.items():
            target = self.release / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            hashes[name] = hashlib.sha256(target.read_bytes()).hexdigest()
        body = {"schema": "bvh.release.manifest/1", "revision": revision,
                "installed_at": "2026-01-01T00:00:00+00:00",
                "source": "repo@" + revision, "files": hashes}
        self.manifest.write_text(json.dumps(body, indent=2, sort_keys=True),
                                 encoding="utf-8")
        self.files = dict(files)
        return body

    def authorize(self, revision):
        self.authorized_path.write_text(json.dumps({"revision": revision}),
                                        encoding="utf-8")

    def store(self, create=True, migrations=None):
        return state_schema.open_control(
            self.db, create=create,
            migrations=migrations or state_schema.CONTROL_MIGRATIONS)

    def newer_store(self):
        migrations = tuple(state_schema.CONTROL_MIGRATIONS) + (
            state_schema.Migration(state_schema.CONTROL_VERSION + 1,
                                   "the version after this one", ()),)
        if self.db.exists():
            self.db.unlink()
        return self.store(create=True, migrations=migrations)

    def migrated_store(self):
        """A store whose incident import has run (S2-P11-B's precondition)."""
        conn = self.store()
        state_schema.set_incidents_source(conn, "control.db")
        return conn

    def config(self, **over):
        body = {"db": str(self.db), "spool": str(self.spool),
                "state": str(self.state), "custody": str(self.custody),
                "gov": str(self.gov), "sessions": str(self.sessions),
                "manifest": str(self.manifest),
                "authorized": str(self.authorized_path),
                "adapters": "fake", "page_ticket": adapter_doubles.TICKET,
                "targets": [dict(TARGET)], "cap": dict(CAP),
                "roster": ["fake/one", "fake/two"]}
        body.update(over)
        return body

    def close(self):
        force_remove(self.tmp)


def reading(**over):
    row = {"free_bytes": quota.DISK_FLOOR + 5 * quota.WORKTREE_LEASE_BYTES,
           "ram_bytes": 3 * 1024 ** 3, "wt_bytes": 0, "cache_bytes": 0,
           "session_bytes": 0, "provider_in_flight": None,
           "provider_input_tokens": None, "provider_credit": None,
           "provider_source": "tick"}
    row.update(over)
    return row


def events(conn, entity_type=None, kind=None):
    sql, args, clauses = "SELECT * FROM events", [], []
    if entity_type is not None:
        clauses.append("entity_type=?")
        args.append(entity_type)
    if kind is not None:
        clauses.append("kind=?")
        args.append(kind)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return conn.execute(sql + " ORDER BY seq", tuple(args)).fetchall()


def plain(path):
    """A Windows path with 8.3 names and case resolved (the runner's TEMP is one)."""
    text = os.path.abspath(str(path))
    if text.startswith("\\\\?\\"):
        text = text[4:]
    try:
        text = os.path.realpath(text)
    except OSError:
        pass
    return os.path.normcase(text)


class GovCase(unittest.TestCase):
    """A temporary root, a saved environment, and the shipped start-up path."""

    REVISION = REVISION
    ENV = ("PYTHONPYCACHEPREFIX", "BVH_ROOT", "BVH_PATH_STATE", "BVH_PATH_CUSTODY",
           "BVH_PATH_GOV", "BVH_PATH_SPOOL", "BVH_PATH_SESSIONS", "BVH_PATH_WT",
           "BVH_PATH_CACHE", "TEMP", "TMP", "TMPDIR")

    def setUp(self):
        self.saved = {name: os.environ.get(name) for name in self.ENV}
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        # this workstation starts Python with a cache prefix; the test process
        # takes it back so a tick can run, and the guard's own test sets it again
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        self.roots = Roots(revision=self.REVISION)
        self.conn = self.roots.migrated_store()
        self.addCleanup(self._tidy)

    def _tidy(self):
        try:
            self.conn.close()
        except Exception:
            pass
        try:
            self.roots.close()
        finally:
            for name, value in self.saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            sys.pycache_prefix = self.saved_prefix

    def governor(self, **over):
        """The governor, started the way it ships, on the fake adapter family.

        S7a-C's seat verdict is a seam: unless a test registers its own, this one
        stands in for `gov/seats.py` and names the first model of the roster, so
        the driver can show a start with a model the way the shipped path will.
        """
        import gov
        if over.pop("seats", True):
            # the kit's stand-in takes the seam's one contract (Y1): a test's
            # seat is the test's, and a governor without one starts nothing
            gov.register("seats", lambda target, *, models=None, lock=None,
                         observed=None: {
                             "ok": True, "model": (models or ["fake/one"])[0],
                             "state": "passed",
                             "reason": "the kit's stand-in for S7a-C",
                             "lock": "checked" if lock is not None else "none",
                             "observed": bool(observed)})
        seats_table = over.pop("seats_table", None)
        body = self.roots.config(**over)
        if seats_table is not None:
            body["seats"] = seats_table
        governor = tick.Governor(body)
        self.addCleanup(governor.close)
        return governor

    def tick(self, governor=None):
        """One tick; a governor this call made does not outlive it."""
        mine = governor is None
        governor = governor or self.governor()
        try:
            return governor.run_tick()
        finally:
            if mine:
                governor.close()
                self._made = None

    def tracker(self, governor):
        return governor._raw_tracker

    def host(self, governor):
        return governor.host.fake


def refused(case, function, code, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except Exception as exc:                   # noqa: BLE001 - the code decides
        case.assertEqual(getattr(exc, "code", None), code,
                         "%s: %s" % (type(exc).__name__, exc))
        return exc
    case.fail("no refusal; expected %r" % (code,))
