"""gov_kit — shared helpers for the governor's tests (S7a P1/P2).

Every test builds its own temporary governor root (the store, the spool, the
state root, the custody folder, one release folder and its manifest) and puts it
away again; nothing touches a real governor root, this machine's running loop or
the network. `os.environ` and the working directory are saved and restored.

The fake tracker is the repository's own (`core/tests/adapter_doubles.py`): one
seeded ticket, comments with ids, a key lookup. It is imported, not copied.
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

for _path in (CORE, GOV, CORE_TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import outbound_gate  # noqa: E402
import state_schema  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
REVISION = "1c011f4fb183807f7821a0062c615c448f308283"


def force_remove(path):
    """Remove a temporary root; Windows refuses while a handle is open, briefly."""
    for _attempt in range(5):
        try:
            shutil.rmtree(str(path), ignore_errors=False)
            return
        except OSError:
            time.sleep(0.1)
    shutil.rmtree(str(path), ignore_errors=True)


class EnvGuard:
    """Put back every environment variable a test changed."""

    def __init__(self, *names):
        self.names = names
        self.saved = {name: os.environ.get(name) for name in names}

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, trace):
        self.restore()
        return False

    def restore(self):
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class Clock:
    """A fixed clock a test can move; every stored time is zoned UTC."""

    def __init__(self, text="2026-12-24T00:00:00+00:00"):
        self.text = text

    def __call__(self):
        return self.text

    def set(self, text):
        self.text = text
        return self


class Roots:
    """One temporary governor root, and the configuration that names it."""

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
        self.files = dict(files if files is not None else
                          {"gov/tick.py": "the tick\n"})
        self.revision = revision
        self.write_release(self.revision, self.files)
        self.authorize(self.revision if authorized is None else authorized)

    # -- the release -------------------------------------------------------
    def write_release(self, revision, files):
        """The release folder and its manifest, as P6's installer writes them."""
        for name in list(self.files):
            target = self.release / name
            if target.is_file() and name not in files:
                target.unlink()
        hashes = {}
        for name, text in files.items():
            target = self.release / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            hashes[name] = _sha256(target)
        body = {"schema": "bvh.release.manifest/1", "revision": revision,
                "installed_at": "2026-12-24T00:00:00+00:00",
                "source": "repo@" + revision, "files": hashes}
        self.manifest.write_text(json.dumps(body, indent=2, sort_keys=True),
                                 encoding="utf-8")
        self.files = dict(files)
        return body

    def authorize(self, revision):
        self.authorized_path.write_text(
            json.dumps({"revision": revision}), encoding="utf-8")

    # -- the store ---------------------------------------------------------
    def store(self, create=True, migrations=None):
        return state_schema.open_control(
            self.db, create=create,
            migrations=migrations or state_schema.CONTROL_MIGRATIONS)

    @staticmethod
    def mark_incidents_migrated(conn):
        """What S2-P11-B's import records: the incident store is in control.db.

        Until that import runs, the outbound gate refuses every write (STO-4,
        fail closed) — which is the honest reading of this head, so every test
        that expects a write to leave states it first.
        """
        return state_schema.set_incidents_source(conn, "control.db")

    def newer_store(self):
        """A store written at the schema version after this one."""
        migrations = tuple(state_schema.CONTROL_MIGRATIONS) + (
            state_schema.Migration(state_schema.CONTROL_VERSION + 1,
                                   "the version after this one", ()),)
        if self.db.exists():
            self.db.unlink()
        return self.store(create=True, migrations=migrations)

    # -- the configuration -------------------------------------------------
    def config(self, **over):
        body = {"db": str(self.db), "spool": str(self.spool),
                "state": str(self.state), "custody": str(self.custody),
                "gov": str(self.gov), "sessions": str(self.sessions),
                "manifest": str(self.manifest),
                "authorized": str(self.authorized_path),
                "policy": POLICY, "page_ticket": adapter_doubles.TICKET,
                "repo": "example/assignment"}
        body.update(over)
        return body

    def close(self):
        force_remove(self.tmp)


def _sha256(path):
    import hashlib
    digest = hashlib.sha256()
    with open(str(path), "rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def tracker():
    return adapter_doubles.StrictTracker()


def gated(adapter, conn, lane="governor", policy=POLICY):
    """The tracker behind the outbound gate, as the page path requires."""
    return outbound_gate.OutboundGate(
        conn=conn, lane=lane, policy=policy).gated_tracker(adapter)


def write_request(root, sid, request_id, verb, payload=None, ticket_key=None,
                  register_revision=0):
    """One spool request file, written the way `state_service` reads it."""
    import state_service
    request = ifc.StateRequest(request_id=request_id, sid=sid, verb=verb,
                               register_revision=register_revision,
                               ticket_key=ticket_key, payload=payload or {})
    state_service.write_request(root.spool, request)
    return Path(root.spool) / sid / ("req-%s.json" % request_id)


def answer(root, sid, request_id):
    """The answer file's body, or None while the sender still waits."""
    import state_service
    try:
        return state_service.read_answer(root.spool, sid, request_id)
    except state_service.AnswerPending:
        return None


def events(conn, entity_type=None, kind=None):
    sql, args = "SELECT * FROM events", []
    clauses = []
    if entity_type is not None:
        clauses.append("entity_type=?")
        args.append(entity_type)
    if kind is not None:
        clauses.append("kind=?")
        args.append(kind)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY seq"
    return conn.execute(sql, tuple(args)).fetchall()


class GovCase(unittest.TestCase):
    """A temporary root, a saved environment and a clean tidy-up."""

    REVISION = REVISION

    def setUp(self):
        self.env = EnvGuard("PYTHONPYCACHEPREFIX", "BVH_ROOT", "BVH_PATH_STATE",
                            "BVH_PATH_CUSTODY", "BVH_PATH_GOV", "BVH_PATH_SPOOL",
                            "BVH_PATH_SESSIONS", "BVH_PATH_WT", "BVH_PATH_CACHE",
                            "TEMP", "TMP", "TMPDIR")
        self.env.__enter__()
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        self.roots = Roots(revision=self.REVISION)
        self.addCleanup(self._tidy)
        self.clock = Clock()

    def _tidy(self):
        try:
            self.roots.close()
        finally:
            self.env.restore()

    def store(self):
        conn = self.roots.store()
        self.addCleanup(conn.close)
        return conn


def refused(case, function, code, *args, **kwargs):
    """Call and assert one documented refusal with its code."""
    try:
        function(*args, **kwargs)
    except (ifc.InterfaceRefused,) as exc:
        case.assertEqual(exc.code, code, str(exc))
        return exc
    except Exception as exc:                     # noqa: BLE001 - the two types
        actual = getattr(exc, "code", None)
        case.assertEqual(actual, code, "%s: %s" % (type(exc).__name__, exc))
        return exc
    case.fail("no refusal; expected %r" % (code,))
