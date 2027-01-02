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
import subprocess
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
import plan_home  # noqa: E402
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

#: WIRE-A: the CFG-1 project every kit target is dispatched under. The statuses
#: are the fake tracker's own words; the selection is derived from the targets
#: (`Roots.config`), so a test that names its own targets is selected for them.
PROJECT = {
    "schema": "bvh.project-config/v1",
    "project_id": "proj-kit",
    "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                "project": "PROJ",
                "statuses": {"workable": ["In Progress", "CODING"],
                             "done": ["DONE"], "held": ["BLOCKED"]}},
    "code": {"host": "fixture-host", "repo": "org/name"},
    "selection": {"keys": [adapter_doubles.TICKET]},
    "plan_home": {"kind": "comment"},
    "verification": {"trusted_commands": [["make"]]},
    "settings": {"release_refs": []},
    "policy": {},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
}
#: The doubled board's own words (`durable_tracker.read_settings`): `Done` and
#: `Won't Do` are its done statuses. A project that states other words is drift
#: and the settings gate refuses its dispatch; the kit's own tests do not read
#: this (they override the tracker's `read_settings`), but a case that runs the
#: tracker file itself must take the words it will be judged against.
BOARD_STATUSES = {"workable": ["In Progress", "CODING"],
                  "done": ["Done", "Won't Do"], "held": ["BLOCKED"]}


def project_for_board(targets, prefix="S7B2"):
    """`PROJECT` with the board's truthful words, selected for the targets' keys."""
    import copy
    body = copy.deepcopy(PROJECT)
    body["tracker"]["project"] = prefix
    body["tracker"]["statuses"] = copy.deepcopy(BOARD_STATUSES)
    keys = []
    for one in targets or ():
        ticket = one.get("tracker_ticket") if isinstance(one, dict) else None
        if ticket and ticket not in keys:
            keys.append(ticket)
    body["selection"] = {"keys": keys or [adapter_doubles.TICKET]}
    return body


#: The plan every kit target starts on: the fake tracker's own row for a ticket
#: (`StrictTracker.plans`), recorded as an owner plan the ledger approves. The
#: text is the row's body and the digest is that text's own: a start's order
#: reads the text back and refuses a digest the text does not hash to.
KIT_PLAN_TEXT = ("## Implementation Plan\n"
                 "Status: APPROVED\n"
                 "1. Read the fixture.\n"
                 "2. Answer with a refusal.\n")
KIT_PLAN = {"locator": "comment:1",
            "digest": plan_home.digest_of(KIT_PLAN_TEXT), "version": "v1",
            "author": "acct-owner", "body": KIT_PLAN_TEXT}


def _give_room():
    measured = tick.reading_now

    def reading_now(*args, **kwargs):
        return dict(measured(*args, **kwargs), **ROOM)

    tick.reading_now = reading_now


_give_room()


#: The kit's machine, for a governor started as a *process*: GitHub's runner has
#: no Kimi app, no Superpowers plugin and no gitleaks under the tools root, so a
#: seat there would be refused before any lane. These are the values the files
#: below carry; the scanner's one question (`gitleaks --version`) is answered
#: by `smoke/low_disk`, which reads `BVH_MISSION_GITLEAKS`.
MACHINE = {"kimi_code": "2.11.0", "superpowers": "7.0.1",
           "gitleaks": "8.28.0"}
#: The four observers' files, relative to `<tmp>/machine` (core/preflight.py).
MACHINE_FILES = (
    ("kimi/server/instances/kit.json",
     {"host_version": MACHINE["kimi_code"], "heartbeat_at": 1}),
    ("kimi/plugins/managed/superpowers/package.json",
     {"version": MACHINE["superpowers"]}),
    ("tools/gitleaks.exe", "answered by smoke/low_disk"),
)


def machine_env(tmp, *, write=True):
    """The kit's machine under `<tmp>/machine`: its files, and the paths to them.

    One helper for every fixture that starts a governor as its own process (the
    mission and the S7b smokes). With `write=False` only the overrides are
    returned, for a child environment built beside an existing folder.
    """
    machine = Path(tmp) / "machine"
    if write:
        for rel, body in MACHINE_FILES:
            out = machine / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(body if isinstance(body, str) else json.dumps(body),
                           encoding="utf-8")
    return {"BVH_PATH_KIMI_HOME": str(machine / "kimi"),
            "BVH_PATH_SKILLS": str(machine / "kimi" / "skills"),
            "BVH_PATH_TOOLS": str(machine / "tools"),
            "BVH_MISSION_GITLEAKS": MACHINE["gitleaks"]}


def machine_lock(tmp, *, environment=None, lock=None):
    """The RUN-1 lock the kit's machine answers; the path, and the env it read.

    The lock names exactly what the machine's own observers then report, so the
    seat preflight passes for the reason it is meant to pass: the four components
    are there and match. The gitleaks reading is the kit's value (the file is a
    placeholder; `smoke/low_disk` answers the program's question).
    """
    import preflight
    env = dict(environment if environment is not None else os.environ)
    env.update(machine_env(tmp, write=False))
    observed = {name: preflight.observe(name, env)
                for name in preflight.REQUIRED if name != "gitleaks"}
    observed["gitleaks"] = {"version": MACHINE["gitleaks"]}
    licences = {"kimi_code": "proprietary", "superpowers": "MIT",
                "gitleaks": "MIT", "python": "PSF-2.0"}
    components = {}
    for name in preflight.REQUIRED:
        seen = observed.get(name) or {}
        components[name] = {"version": str(seen.get("version") or "0"),
                            "licence": licences.get(name, "unknown"),
                            "sha256": None}
    path = Path(lock) if lock is not None else Path(tmp) / "versions.lock.json"
    path.write_text(json.dumps({"schema": "bvh.versions/v1",
                                "components": components}, indent=1,
                               sort_keys=True), encoding="utf-8")
    return str(path), env


def seed_plans(db, tracker, targets, *, at="2026-12-24T00:00:00"):
    """The owner's plan for each target's ticket: a start is ordered on one.

    PLN-3: the ledger must hold a current plan whose digest is the text the
    tracker answers. The text is this kit's (`KIT_PLAN`), and the rows are the
    owner's act — a fixture that runs the governor as a process seeds them in the
    store the process opens, and publishes the text where its tracker holds it.
    """
    import interfaces as ifc
    import ledger as ledger_module
    import plan_home
    digest = plan_home.digest_of(KIT_PLAN_TEXT)
    store = ledger_module.Ledger.open(db)
    try:
        conn = store.connection()
        for target in targets or ():
            ticket = target.get("tracker_ticket") if isinstance(target, dict) \
                else None
            if not ticket:
                continue
            current = tracker.read_plan(ticket)
            tracker.publish_plan(
                ticket, ifc.PlanView("comment:1", digest, "",
                                      KIT_PLAN_TEXT),
                current.version, "bvh:plan:%s" % ticket)
            plan = tracker.read_plan(ticket)
            if conn.execute("SELECT 1 FROM tickets WHERE key=?",
                            (ticket,)).fetchone() is None:
                store.create_ticket(conn, ticket, "the kit's ticket", at=at)
            store.record_plan(conn, "plan-" + ticket, ticket, plan.locator,
                              digest, state="VERIFIED",
                              digest_source="owner_plan",
                              owner_source_id=KIT_PLAN["author"], at=at)
            plan_home.record_current(
                store, conn, ticket, digest=digest, locator=plan.locator,
                version=plan.version, author_source=KIT_PLAN["author"],
                cause="owner_plan_consumed", at=at)
    finally:
        store.close()


def install_lane_workspace(case):
    """A lane's folder, branch and base in a fixture with no git repository.

    `gov/lane_order.py` reads `lane_workspace.folder_of(governor, lane) ->
    {path, branch, base_sha}`. The shipped module makes a real worktree and
    needs a repository, so a fixture that has none installs this stand-in with
    the same signature and the same answer shape — one folder per lane under the
    state root, the lane's branch, the base the target names.
    """
    if "lane_workspace" in sys.modules and \
            not getattr(sys.modules["lane_workspace"], "__file__", None):
        return                                   # the stand-in is already installed
    import types
    module = types.ModuleType("lane_workspace")

    def folder_of(governor, lane):
        path = Path(governor.state) / "lanes" / str(lane).replace("/", "-")
        path.mkdir(parents=True, exist_ok=True)
        base = ""
        for document in getattr(governor, "targets", ()) or ():
            if isinstance(document, dict) and str(document.get("lane")) == str(lane):
                base = str(document.get("base_ref") or "")
        return {"path": str(path), "branch": "step/%s" % (str(lane).strip("/"),),
                "base_sha": base}

    module.folder_of = folder_of

    def placed(governor, clone=None):
        return True

    module.placed = placed

    def prepare(governor, target, lease_id, at=None, clone=None):
        """The fixture's placement: the folder the read answers, made."""
        answer = folder_of(governor, target.lane
                           if hasattr(target, "lane") else target)
        Path(answer["path"]).mkdir(parents=True, exist_ok=True)
        return {"state": "prepared", "path": answer["path"],
                "branch": answer["branch"], "base_sha": answer["base_sha"],
                "lease_id": lease_id}

    module.prepare = prepare

    class Refused(RuntimeError):
        def __init__(self, call, code, detail=None):
            self.call, self.code, self.detail = call, code, detail
            super().__init__(detail or code)

    def confirm(host, sid, path, folder=None):
        record = host.session(sid)
        metadata = getattr(record, "metadata", None) or {}
        cwd = getattr(record, "cwd", None) or metadata.get("cwd")
        if not cwd or str(cwd) != str(path):
            raise Refused("confirm", "adapter_unknown",
                          "the host shows %r, not %r" % (cwd, path))
        return {"state": "confirmed", "path": str(path)}

    def release(governor, lane, at=None):
        return {"state": "released", "lane": str(lane)}

    def abandon(governor, lane, at=None):
        return {"state": "abandoned", "lane": str(lane)}

    module.confirm = confirm
    module.release = release
    module.abandon = abandon
    module.WorkspaceRefused = Refused
    sys.modules["lane_workspace"] = module

    def remove():
        saved = sys.modules.pop("lane_workspace", None)
        if saved is not module:              # a later install put another back
            sys.modules["lane_workspace"] = saved

    case.addCleanup(remove)


def force_remove(path):
    for _attempt in range(5):
        try:
            shutil.rmtree(str(path), ignore_errors=False)
            return
        except OSError:
            time.sleep(0.1)
    shutil.rmtree(str(path), ignore_errors=True)


#: The workstation's git first: `C:\Dev\bin\git` (a managed shim) refuses
#: `git init` with exit 0xFFFF0000, and a fixture's checkout is a real repo.
GIT_CANDIDATES = (r"C:\Program Files\Git\cmd\git.exe",
                  r"C:\Program Files\Git\bin\git.exe",
                  r"C:\Program Files\Git\mingw64\bin\git.exe", "git")


def real_git():
    """The first git on this machine that answers `--version`."""
    for one in GIT_CANDIDATES:
        try:
            run = subprocess.run([one, "--version"], capture_output=True,
                                 text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if run.returncode == 0:
            return one
    return "git"


def _git_env(git):
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(Path(git).parent), env.get("PATH", "")])
    env.update({"GIT_AUTHOR_NAME": "a fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "a fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})
    return env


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
        self._checkout = None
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

    def checkout(self):
        """A real repository, its base branch and that branch's commit.

        A start cuts a worktree from a real clone (STO-1), so every fixture that
        starts a lane is given one: a bare repository, one commit on the base
        branch, and a clone beside them. The fixture's doubled code host answers
        this commit for the base ref (`gov/adapters.py`'s `_point_fake_host`).
        """
        if self._checkout is not None:
            return self._checkout
        git = real_git()
        env = _git_env(git)

        def run(args, cwd=None):
            done = subprocess.run([git] + list(args), cwd=str(cwd or self.tmp),
                                  capture_output=True, text=True, timeout=300,
                                  env=env)
            if done.returncode != 0:
                raise RuntimeError("git %s failed: %s"
                                   % (" ".join(args), done.stderr[-400:]))
            return done
        remote = self.tmp / "remote.git"
        seed = self.tmp / "seed"
        repo = self.tmp / "checkout"
        run(["init", "--bare", "--quiet", str(remote)])
        run(["init", "--quiet", str(seed)])
        (seed / "README.md").write_text("an invented project\n", encoding="utf-8")
        run(["add", "README.md"], seed)
        run(["commit", "--quiet", "-m", "the base commit"], seed)
        run(["branch", "-M", adapter_doubles.BASE_REF], seed)
        run(["remote", "add", "origin", str(remote)], seed)
        run(["push", "--quiet", "origin", adapter_doubles.BASE_REF], seed)
        # the bare repository's default branch is the base, so the clone checks
        # that branch out (a bare init leaves HEAD on master, which it lacks)
        run(["symbolic-ref", "HEAD",
             "refs/heads/" + adapter_doubles.BASE_REF], remote)
        run(["clone", "--quiet", "--branch", adapter_doubles.BASE_REF,
             str(remote), str(repo)])
        sha = run(["rev-parse", "HEAD"], repo).stdout.strip()
        self._checkout = (str(repo), sha)
        return self._checkout

    def branch(self, name):
        """One more branch in the fixture's clone and its remote, at a new commit.

        A test whose bases are not the kit's one base names them here: the
        branch is pushed to the clone's own remote, so a start can fetch it, and
        its commit exists, so a worktree can be cut at it.
        """
        repo, _sha = self.checkout()
        git = real_git()
        env = _git_env(git)

        def run(args, cwd=None):
            done = subprocess.run([git] + list(args), cwd=str(cwd or repo),
                                  capture_output=True, text=True, timeout=300,
                                  env=env)
            if done.returncode != 0:
                raise RuntimeError("git %s failed: %s"
                                   % (" ".join(args), done.stderr[-400:]))
            return done
        run(["checkout", "--quiet", "-B", name])
        run(["commit", "--quiet", "--allow-empty", "-m",
             "a fixture commit on %s" % name])
        run(["push", "--quiet", "origin", name])
        sha = run(["rev-parse", "HEAD"]).stdout.strip()
        run(["checkout", "--quiet", adapter_doubles.BASE_REF])
        return sha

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
        targets = over.get("targets")
        if targets is None:
            targets = [dict(TARGET)]
        body = {"db": str(self.db), "spool": str(self.spool),
                "state": str(self.state), "custody": str(self.custody),
                "gov": str(self.gov), "sessions": str(self.sessions),
                "manifest": str(self.manifest),
                "authorized": str(self.authorized_path),
                "adapters": "fake", "page_ticket": adapter_doubles.TICKET,
                "targets": [dict(one) for one in targets], "cap": dict(CAP),
                "roster": ["fake/one", "fake/two"],
                "project": self.project_for(targets)}
        # the kit's project is the one accepted: the hash the read computes is
        # of this document's canonical text (the governor reads it through
        # `adapters.read_project`, which refuses one nobody accepted)
        import hashlib
        body["project_sha256"] = hashlib.sha256(
            json.dumps(body["project"], sort_keys=True).encode("utf-8")
        ).hexdigest()
        body.update({key: value for key, value in over.items()
                     if key != "targets"})
        # a config named by *path* carries its own hash (the caller's, of the
        # file); one handed over as a document is hashed as the read hashes it
        if isinstance(over.get("project"), dict):
            body["project_sha256"] = hashlib.sha256(
                json.dumps(over["project"], sort_keys=True).encode("utf-8")
            ).hexdigest()
        return body

    @staticmethod
    def project_for(targets):
        """The kit's project, selected for the tickets the targets name."""
        import json
        body = json.loads(json.dumps(PROJECT))
        keys = []
        for one in targets:
            if not isinstance(one, dict):
                continue
            ticket = one.get("tracker_ticket")
            if ticket and ticket not in keys:
                keys.append(ticket)
        body["selection"] = {"keys": keys or [adapter_doubles.TICKET]}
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


#: The room a governor **child process** is given (S7b-2's shim): a sitecustomize
#: that answers the kit's own fixture reading for `shutil.disk_usage`, never a
#: config key of the shipped governor. GitHub's runner has about 25 GB free and
#: the governor pauses below 50 GB, so a child without it pauses a tick the
#: suite expects to dispatch; the kit's in-process reading is already room.
LOW_DISK = Path(__file__).resolve().parent / "smoke" / "low_disk"


def governor_start(script, args=(), extra=("-X", "utf8"), root=None):
    """The argv of one **governor** child: the shipped `py_start`, never a copy.

    A governor started beside a release is started by its definition
    (`-X pycache_prefix=<root>/.pycache-never-read -B`, STO-1[4]); the tick
    refuses any other start when a release manifest is present, so every test
    that starts one asks `py_start` for the argv. A lane's own child is not a
    governor and is not started here.
    """
    import py_start
    return py_start.start(sys.executable, script, list(args),
                          root=root, extra_flags=list(extra))


def child_env(environ=None, *, extra=(), temp=None, low_disk=True, **overrides):
    """The one environment a governor child process is given.

    PYTHON* variables are cleared the way the suite clears them (a cache prefix
    on this workstation would otherwise reach the child), `TEMP`/`TMP` are the
    caller's folder when one is named, `LOW_DISK` is put first on `PYTHONPATH`
    (with `extra` paths after it — a clock step — and any `PYTHONPATH` the
    caller already holds last), and `overrides` are set verbatim. Every test
    that starts `gov/tick.py` or another governor command goes through this
    call; a second copy of it is how the runner's 25 GB turns a green suite red.
    """
    env = {key: value for key, value in (environ or os.environ).items()
           if not key.upper().startswith("PYTHON")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if temp is not None:
        env["TEMP"] = str(temp)
        env["TMP"] = str(temp)
    # the room comes FIRST on the path on purpose: a shim patches after it has
    # chained to the next one on the path, so the first is the one whose patch
    # stands. The test's room therefore wins over a machine's or a proof's shim
    # that comes after it (a simulation of a small disk) — 25 GB is what such a
    # shim simulates, never what the child is asked to believe.
    parts = []
    #: the proof's own switch (`BVH_TEST_ROOM=off`): run the suite on a simulated
    #: small machine *without* the room and see the tests that start a governor
    #: child go red; nothing in the product reads it
    if low_disk and (environ or os.environ).get("BVH_TEST_ROOM", "").lower() != "off":
        parts.append(str(LOW_DISK))
    parts.extend(str(one) for one in extra if one)
    held = (environ or os.environ).get("PYTHONPATH")
    if held:
        parts.extend(one for one in held.split(os.pathsep) if one)
    if parts:
        env["PYTHONPATH"] = os.pathsep.join(parts)
    env.update({str(key): str(value) for key, value in overrides.items()})
    return env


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
        self.wt = self.roots.tmp / "wt"
        self.wt.mkdir(parents=True, exist_ok=True)
        # a start makes a real worktree under `paths.get("wt")`; a fixture keeps
        # that under its own root, never the workstation's
        os.environ["BVH_PATH_WT"] = str(self.wt)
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
        seed = over.pop("plans", True)
        if "repo_checkout" not in over:
            # every lane starts in its own folder (STO-1): the fixture's real
            # clone and the base commit its doubled host will answer
            over["repo_checkout"] = self.roots.checkout()[0]
        body = self.roots.config(**over)
        if seats_table is not None:
            body["seats"] = seats_table
        governor = tick.Governor(body)
        self.addCleanup(governor.close)
        if not body.get("repo_checkout"):
            # no repository in this fixture: the workspace's read is the
            # stand-in's, with the shipped signature (`folder_of`, `placed`)
            install_lane_workspace(self)
            self._prepare_lane_folders(governor)
        self._settings_present(governor._raw_tracker, body.get("project"),
                               governor._raw_code_host)
        runs = getattr(governor._raw_code_host, "runs", None)
        if isinstance(runs, dict):
            # the double's newest run on main failed, and a red main is a page of
            # its own (GOV-7): a test that needs it red says so itself
            runs.pop("run-2", None)
        if seed:
            self.seed_plans(governor, body)
        return governor

    @staticmethod
    def _prepare_lane_folders(governor):
        """The lanes' working folders, as the workspace prepares them (STO-1).

        `gov/lane_order.py` refuses an order whose folder is not there: the
        workspace makes it before the order is written. A fixture that runs the
        workspace's read on a machine with no git repository gets the folder the
        read answers, made here the way a start would find it.
        """
        try:
            import lane_workspace
        except ImportError:                      # noqa: BLE001 - nothing to make
            return
        try:
            if getattr(lane_workspace, "__file__", None) and \
                    lane_workspace.placed(governor):
                # the shipped workspace: the start prepares the folder itself
                return
        except Exception:                        # noqa: BLE001 - a stub's own answer
            pass
        for document in getattr(governor, "targets", ()) or ():
            if not isinstance(document, dict):
                continue
            try:
                answer = lane_workspace.folder_of(governor, document.get("lane"))
            except Exception:                    # noqa: BLE001 - a test's own stub
                continue
            path = (answer or {}).get("path") if isinstance(answer, dict) else None
            if path:
                Path(path).mkdir(parents=True, exist_ok=True)

    def seed_plans(self, governor, config):
        """An owner plan for every target's ticket, and settings the project shows.

        The plan gate refuses a start without a published plan whose digest the
        ledger's current event and `plan_approved` both approve; the kit's fake
        tracker holds one row per ticket (`KIT_PLAN`), and this records it as the
        owner's own. The settings preflight (CFG-2) refuses a dispatch while a
        mandatory setting is unknown, so the kit's own adapters answer the words
        the project declares — a fixture whose tracker and config disagree is not
        a project this governor can check.
        """
        import ledger as ledger_module
        import plan_home
        try:
            conn = self.conn
            conn.execute("SELECT 1 FROM tickets LIMIT 1")
        except Exception:                      # noqa: BLE001 - a store a test closed
            # the test is about a store this governor cannot read; the tick's
            # own typed refusal is what it proves, and there is nothing to seed
            return None
        store = ledger_module.Ledger(conn=conn)
        tracker = governor._raw_tracker
        if not hasattr(tracker, "plans"):
            return None
        keys = [one.get("tracker_ticket") for one in
                (config.get("targets") or ()) if isinstance(one, dict)]
        planless = (tracker.contract_seed().get("planless_key")
                    if hasattr(tracker, "contract_seed") else None)
        keys += [key for key in sorted(getattr(tracker, "tickets", {}) or {})
                 if key != planless]
        seen = set()
        for ticket in keys:
            if not isinstance(ticket, str) or not ticket or ticket in seen:
                continue
            seen.add(ticket)
            # a target's ticket stands on the doubled board too: the start's
            # order names its title, and a ticket the board does not hold is not
            # a ticket this governor can order (the kit names them)
            tickets = getattr(tracker, "tickets", None)
            if isinstance(tickets, dict) and ticket not in tickets:
                tickets[ticket] = ifc.TicketView(ticket, "In Progress", 1,
                                                 title="the kit's ticket")
            tracker.plans[ticket] = ifc.PlanView(KIT_PLAN["locator"],
                                                 KIT_PLAN["digest"],
                                                 KIT_PLAN["version"],
                                                 KIT_PLAN["body"])
            done = list(((config.get("project") or {}).get("tracker") or {})
                        .get("statuses", {}).get("done") or ())
            ticket_row = (getattr(tracker, "tickets", {}) or {}).get(ticket)
            if ticket_row is not None and done and getattr(
                    ticket_row, "state", None) in done:
                if self.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                                     (ticket,)).fetchone() is None:
                    store.create_ticket(self.conn, ticket, "the kit's ticket",
                                        at="")
                self.conn.execute("UPDATE tickets SET state='DONE' WHERE key=?",
                                  (ticket,))
                self.conn.commit()
                continue
            if self.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                                 (ticket,)).fetchone() is None:
                store.create_ticket(self.conn, ticket, "the kit's ticket", at="")
            plan_id = "kit-" + ticket
            if self.conn.execute("SELECT 1 FROM plans WHERE id=?",
                                 (plan_id,)).fetchone() is not None:
                continue
            store.record_plan(self.conn, plan_id, ticket, KIT_PLAN["locator"],
                              KIT_PLAN["digest"], state="VERIFIED",
                              digest_source="owner_plan",
                              owner_source_id=KIT_PLAN["author"],
                              at="2026-12-24T00:00:00")
            plan_home.record_current(
                store, self.conn, ticket, digest=KIT_PLAN["digest"],
                locator=KIT_PLAN["locator"], version=KIT_PLAN["version"],
                author_source=KIT_PLAN["author"], cause="owner_plan_consumed",
                at="2026-12-24T00:00:00")

    @staticmethod
    def _settings_present(tracker, project, code_host):
        """The kit's adapters answer the project's own words, all present."""
        done = []
        if isinstance(project, dict):
            done = list((project.get("tracker") or {}).get("statuses", {})
                        .get("done") or ())
        done = done or ["DONE"]

        def read_settings():
            views = [ifc.SettingView("done_statuses", "present",
                                     "\n".join(done))]
            views += [ifc.SettingView("owner_only:" + one, "present",
                                      "owner only") for one in done]
            views += [ifc.SettingView("transition_automations_off", "present",
                                      "owner only"),
                      ifc.SettingView("smart_commits_off", "present",
                                      "disabled")]
            return views

        def host_settings(ref):
            return [ifc.SettingView("no_direct_push", "present", "owner only"),
                    ifc.SettingView("owner_only_merge", "present", "owner only"),
                    ifc.SettingView("pr_only", "present", "required"),
                    ifc.SettingView("required_checks", "present",
                                    "pinned-check\nsuites"),
                    ifc.SettingView("no_force_push", "present", "refused"),
                    ifc.SettingView("no_deletion", "present", "refused"),
                    ifc.SettingView("governor_approval", "present", "1"),
                    ifc.SettingView("required_approvals", "present", "1")]

        if hasattr(tracker, "read_settings"):
            tracker.read_settings = read_settings
        if hasattr(code_host, "read_settings"):
            code_host.read_settings = host_settings
        return read_settings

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
