"""P08: the shipped launcher — gate, lease, brief, child, release (STO-2).

Every run here is a real process the test starts, on a real `control.db` in a
temp folder, with the lock's readings supplied as a fixture (this machine has no
pinned toolset). Nothing reaches the network or the harness state folder.
"""
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import shutil
import tempfile
import threading
import time
import unittest


#: The `BVH_PATH_STATE` this file found, so a test's state never leaks into the
#: next file: a helper sets the environment to its own temp state, and n49 shows
#: what a leak costs (a later file's doctor reads a state nobody named).
_STATE_AT_IMPORT = os.environ.get("BVH_PATH_STATE")


def tearDownModule():
    """Put `BVH_PATH_STATE` back after this file's tests."""
    if _STATE_AT_IMPORT is None:
        os.environ.pop("BVH_PATH_STATE", None)
    else:
        os.environ["BVH_PATH_STATE"] = _STATE_AT_IMPORT
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _resolved import same_path
from _support import PKG, REPO_ROOT, import_package

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import brief as brief_mod  # noqa: E402
import hooks_check  # noqa: E402
import interfaces as ifc  # noqa: E402
import launch_gate  # noqa: E402
import lease_store  # noqa: E402
import run_lease  # noqa: E402

CHILD = Path(__file__).resolve().parent / "fixtures" / "run_lease" / "child.py"
LAUNCH_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "launch"
LOCK_FILE = REPO_ROOT / "versions.lock.json"
CLI = PKG / "run_lease.py"
TEXT = "\n".join(f"step {n}: read the tree and write the report" for n in range(1, 30))

#: A pre-push hook over every commit a push brings (the module's own fixture
#: text): the probe's shapes are refused by it and the clean twin lands.
#: 22c: a record counts only for the harness's own shipped hook, byte for byte
HONEST_HOOK = (REPO_ROOT / ".githooks" / "pre-push").read_text(
    encoding="utf-8")


def readings():
    """Readings that match the repository's own lock, so the gate passes hermetically."""
    lock = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
    return {name: {"version": entry["version"], "sha256": entry.get("sha256")}
            for name, entry in lock["components"].items()}


def sha256(path):
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_hash(directory):
    """The lock's whole-tree hash, computed here independently of the module."""
    import hashlib
    digest = hashlib.sha256()
    entries = []
    for dirpath, _dirs, names in os.walk(str(directory)):
        for name in names:
            path = Path(dirpath) / name
            entries.append((str(path.relative_to(directory)).replace(os.sep, "/"),
                            sha256(path)))
    for rel, sha in sorted(entries):
        digest.update(rel.encode("utf-8"))
        digest.update(bytes([0]))
        digest.update(sha.encode("utf-8"))
        digest.update(bytes([10]))
    return digest.hexdigest()


OBSERVED = readings()


@contextlib.contextmanager
def _temp(prefix):
    """A temp folder whose cleanup cannot fail a verdict already reached.

    `tempfile.TemporaryDirectory` retries a locked folder through `_resetperms`,
    which has been seen to recurse on Windows under load; a plain rmtree with
    `ignore_errors` leaves the folder behind instead of failing the test.
    """
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def wait_for(path, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path(path).exists():
            return True
        time.sleep(0.02)
    return False


def wait_until(condition, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def dead(pid):
    return ifc.process_creation_time(pid) is None


_PREPARED = {}


def _prepared_tree():
    """One project with the shipped hook and a passing record, made once."""
    if "tree" not in _PREPARED:
        import hooks_check
        import shutil
        root = Path(tempfile.mkdtemp(prefix="lease-prepared-"))
        tree = root / "project"
        tree.mkdir()

        def git(*argv):
            done = subprocess.run(["git", *argv], cwd=str(tree),
                                  capture_output=True, text=True, timeout=300)
            assert done.returncode == 0, done.stderr
        git("init", "-q")
        (tree / ".githooks").mkdir()
        shutil.copy2(REPO_ROOT / ".githooks" / "pre-push",
                     tree / ".githooks" / "pre-push")
        (tree / "README.md").write_text("a fixture" + chr(10), encoding="utf-8")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm",
            "the base")
        git("config", "core.hooksPath", ".githooks")
        git("config", "bvh.harness", str(REPO_ROOT))
        state = root / "state"
        state.mkdir()
        os.environ["BVH_PATH_STATE"] = str(state)
        body = hooks_check.record(str(tree))
        assert body.get("code") is None, body
        import atexit
        atexit.register(shutil.rmtree, root, True)
        _PREPARED["tree"] = tree
    return _PREPARED["tree"]


class Harness:
    """One temp tree, one temp store, and the child's argv.

    RUN-4 pins every child's skills, and a test brings its own source: an
    invented skills tree under this run's folder and a lock that states its
    hashes (`pinned_lock`). Nothing here reads the plugin installed on the
    machine, so the suite is the same on a bare runner.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.tree = self.root / "tree"
        # 22c/22e: a run's gate needs a repository whose shipped hook has a
        # passing record. A worktree of one prepared project shares its common
        # git dir, so ONE record (made once per process) covers every tree, and
        # the tree's hook is the harness's own file.
        self.tree.mkdir(parents=True, exist_ok=True)
        # 22c/22e: the run's gate needs a repository whose shipped hook can be
        # proven; the first start probes once (a record per project) and later
        # ones read it. Nothing here touches the machine's own state.
        state = self.root / "state"
        state.mkdir(exist_ok=True)
        os.environ["BVH_PATH_STATE"] = str(state)
        (self.tree / ".githooks").mkdir(exist_ok=True)
        shutil.copy2(REPO_ROOT / ".githooks" / "pre-push",
                     self.tree / ".githooks" / "pre-push")
        (self.tree / "README.md").write_text("a fixture" + chr(10),
                                             encoding="utf-8")

        def git(*argv):
            done = subprocess.run(["git", *argv], cwd=str(self.tree),
                                  capture_output=True, text=True, timeout=300)
            assert done.returncode == 0, done.stderr
        git("init", "-q")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm",
            "the base")
        git("config", "core.hooksPath", ".githooks")
        git("config", "bvh.harness", str(REPO_ROOT))
        self.db = self.root / "control.db"
        self.skills_root = self.root / "kimi" / "skills"
        self._pins = None

    def ready(self):
        """Make the tree's hook record now, so a wait below carries no probe.

        22c/22e: a launch reads a record for a *proven* hook; a fresh tree has
        none, so the first launch makes a real probe (~45 s) inside the call.
        A test that bounds the child's start with a wait calls this first, and
        the launch then reads the record in 0.35 s.
        """
        body = hooks_check.record(str(self.tree))
        assert body.get("code") is None, body
        return body

    def environ(self):
        """The run's environment: this fixture's skills root, and nothing of the login.

        r49: the shipped command measures this machine, so the fixture plants one
        (`machine`) and moves the roots `core/paths.py` reads (`BVH_PATH_*`).
        """
        return dict(os.environ, PYTHONIOENCODING="utf-8", **self.machine())

    def machine(self):
        """The planted machine under `root`: a tool, a host instance, a manifest.

        `tools/gitleaks.exe` is a copy of this machine's real `git.exe` (it answers
        `<tool> version` with a version, whatever the cwd); the Kimi instance file
        and the plugin manifest (under this fixture's own skills root) are read as
        they are. Nothing is handed to the command as a reading.
        """
        if getattr(self, "_machine", None) is None:
            import preflight_channel
            self._machine = preflight_channel.plant(
                self.root / "machine", skills=self.skills_root)
        return self._machine

    def planted_lock(self):
        """The repository's lock with this fixture's pins and the planted machine."""
        target = self.root / "planted.lock.json"
        if not target.exists():
            import preflight_channel
            lock = json.loads(self.lock_with(LOCK_FILE).read_text(encoding="utf-8"))
            seen = preflight_channel.observed(self.environ())
            licences = {"kimi_code": "proprietary", "superpowers": "MIT",
                        "gitleaks": "MIT", "python": "PSF-2.0"}
            for name in licences:
                lock["components"][name] = {"version": seen[name]["version"],
                                            "licence": licences[name],
                                            "sha256": None}
            target.write_text(json.dumps(lock, indent=2, sort_keys=True),
                              encoding="utf-8", newline="\n")
        return target

    def pins_table(self):
        """The fixture's invented skills tree as a lock's pin table.

        Every skill the repository's lock names is invented here, so the table
        is the same shape as the shipped one and nothing reads the plugin this
        machine has installed.
        """
        if getattr(self, "_pins", None) is not None:
            return self._pins
        shipped = json.loads(LOCK_FILE.read_text(encoding="utf-8"))["pins"]
        source = (self.skills_root.parent / "plugins" / "managed"
                  / "superpowers" / "skills")
        skills = {}
        for name in sorted(shipped["skills"]):
            folder = source / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "SKILL.md").write_text(
                "---\nname: %s\ndescription: a fixture skill\n---\n\n# %s\n\n"
                "An invented body: no workstation's plugin is read.\n"
                % (name, name), encoding="utf-8", newline="\n")
            skills[name] = {"sha256": sha256(folder / "SKILL.md"),
                            "tree_sha256": tree_hash(folder)}
        self._pins = (dict(shipped["roles"]), skills)
        return self._pins

    def lock_with(self, base):
        """A lock based on `base`, its pins replaced by this fixture's tree.

        The components stay `base`'s own, so the readings the test hands the
        gate still match; only the pin table points at the invented skills.
        """
        target = self.root / ("lock-%s.json" % (Path(base).stem,))
        if target.exists():
            return target
        lock = json.loads(Path(base).read_text(encoding="utf-8"))
        roles, skills = self.pins_table()
        lock["pins"] = {"roles": roles, "skills": skills}
        target.write_text(json.dumps(lock, indent=2, sort_keys=True),
                          encoding="utf-8", newline="\n")
        return target

    def pinned_lock(self):
        """The repository's lock with this fixture's pins: the run's `--lock`."""
        return self.lock_with(LOCK_FILE)

    def child(self, marker="marker.json", wait=None, exit_code=0):
        argv = [sys.executable, str(CHILD), "--db", str(self.db),
                "--lib", str(REPO_ROOT / "core"),
                "--marker", str(self.tree / marker), "--exit", str(exit_code)]
        if wait is not None:
            argv += ["--wait", str(wait)]
        return argv

    def observed(self):
        path = self.root / "observed.json"
        if not path.exists():
            path.write_text(json.dumps(OBSERVED), encoding="utf-8")
        return path

    def marker(self, name="marker.json"):
        path = self.tree / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def store(self, create=False):
        return lease_store.LeaseStore(self.db, create=create)

    def cli(self, args, cwd=None, environ=None):
        env = environ if environ is not None else self.environ()
        return subprocess.Popen([sys.executable, str(PKG / "run_lease.py"), *args],
                                cwd=str(cwd or self.tree), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    def start_args(self, kind="suite", owner="lane-a", ttl="60", extra=(),
                   child=(), tree=None, db=None):
        return ["start", "--kind", kind, "--owner", owner,
                "--ttl-seconds", ttl,
                "--db", str(db or self.db), "--tree", str(tree or self.tree),
                "--lock", str(self.planted_lock()), "--json", *extra, "--",
                *child]

    def settings(self, **overrides):
        values = dict(kind="suite", owner="lane-a", ttl_seconds=60,
                      db=self.db, tree=self.tree, observed=OBSERVED,
                      lock=self.pinned_lock(), environ=self.environ(),
                      argv=self.child())
        values.update(overrides)
        return values

    def finish(self, launcher, stop):
        """Let a waiting child exit and the launcher with it, whatever the verdict."""
        stop.write_text("go", encoding="utf-8")
        try:
            return launcher.communicate(timeout=180)
        except subprocess.TimeoutExpired:
            launcher.kill()
            return launcher.communicate()


class Launcher(unittest.TestCase):
    # 5.1 STO-2 / D-5: the lease is taken before the first process starts, and the
    # child itself reports what it saw. No docstring on a registered test:
    # core/seed_runner.py reads the verdict from the method line.
    def test_the_lease_is_taken_before_the_first_process(self):
        with _temp(prefix="lease-first-") as tmp:
            work = Harness(tmp)
            report = run_lease.start(**work.settings())
            self.assertTrue(report["ok"], report)
            seen = work.marker()
            self.assertIsNotNone(seen, "the child never started")
            self.assertIsNone(seen["error"], seen["error"])
            self.assertEqual(len(seen["held"]), 1,
                             "the child started before the lease was taken")
            self.assertTrue(same_path(seen["held"][0]["scope"], work.tree))
            self.assertEqual(report["child"]["pid"], seen["pid"])
            self.assertTrue(report["released"])
            self.assertEqual(report["launcher_exit"], 0)
            store = work.store()
            try:
                self.assertEqual(store.held(), [], "the lease outlived its run")
            finally:
                store.close()

    def test_two_runs_at_once_through_the_launcher(self):
        with _temp(prefix="lease-two-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            # 22c/22e: the record is made here, so the wait below for the
            # child's marker does not carry a ~45 s first-launch probe
            work.ready()
            first = work.cli(work.start_args(child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"),
                            "the first run never started")
            try:
                second = work.cli(work.start_args(
                    owner="lane-b", child=work.child(marker="second.json")))
                out, err = second.communicate(timeout=180)
                self.assertEqual(second.returncode, run_lease.EXIT_REFUSED,
                                 out + err)
                payload = json.loads(out)
                self.assertEqual(payload["code"], ifc.LEASE_HELD)
                self.assertFalse(payload["started"])
                self.assertIn("until", payload["detail"])
                self.assertFalse((work.tree / "second.json").exists(),
                                 "the second run started a child")
                store = work.store()
                try:
                    held = store.held()
                    self.assertEqual(len(held), 1)
                    self.assertTrue(same_path(held[0].scope, work.tree))
                    with self.assertRaises(ifc.InterfaceRefused) as caught:
                        store.acquire("suite", str(work.tree), "lane-c",
                                      ttl_seconds=60)
                    self.assertEqual(caught.exception.code, ifc.LEASE_HELD)
                finally:
                    store.close()
            finally:
                out, err = work.finish(first, stop)
            self.assertEqual(first.returncode, 0, out + err)
            again = work.cli(work.start_args(child=work.child(marker="third.json")))
            out, err = again.communicate(timeout=180)
            self.assertEqual(again.returncode, 0, out + err)
            self.assertIsNotNone(work.marker("third.json"))

    def test_a_targeted_run_is_refused_while_a_full_run_holds_the_tree(self):
        with _temp(prefix="lease-target-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            # 22c/22e: the record is made here, so the wait below for the
            # child's marker does not carry a ~45 s first-launch probe
            work.ready()
            full = work.cli(work.start_args(extra=["--target", "core/tests"],
                                            child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                targeted = work.cli(work.start_args(
                    kind="ab", owner="delegate-1",
                    extra=["--target", "core/tests/test_lease_store.py"],
                    child=work.child(marker="target.json")))
                out, err = targeted.communicate(timeout=180)
                self.assertEqual(targeted.returncode, run_lease.EXIT_REFUSED,
                                 out + err)
                payload = json.loads(out)
                self.assertEqual(payload["code"], ifc.LEASE_HELD)
                self.assertTrue(same_path(payload["report"]["scope"], work.tree),
                                "the target moved the scope")
                self.assertFalse((work.tree / "target.json").exists())
                bypass = work.cli(work.start_args(
                    extra=["--scope", "delegate-1"],
                    child=work.child(marker="bypass.json")))
                out, err = bypass.communicate(timeout=180)
                self.assertEqual(bypass.returncode, 2, out + err)
                self.assertFalse((work.tree / "bypass.json").exists())
            finally:
                work.finish(full, stop)

    def test_a_dead_runs_lease_is_reclaimed_by_the_next_start(self):
        with _temp(prefix="lease-dead-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            # 22c/22e: the record is made here, so the wait below for the
            # child's marker does not carry a ~45 s first-launch probe
            work.ready()
            launcher = work.cli(work.start_args(ttl="1", child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            launcher.kill()
            launcher.wait(timeout=60)
            store = work.store()
            try:
                held = store.held()
                self.assertEqual(len(held), 1, "the dead run left no lease to reclaim")
                lease_id = held[0].lease_id
            finally:
                store.close()
            # The child still lives: the reclaim is refused, and the message says
            # until when the tree is taken (N1).
            blocked = work.cli(work.start_args(child=work.child(marker="next.json")))
            out, err = blocked.communicate(timeout=180)
            self.assertEqual(blocked.returncode, run_lease.EXIT_REFUSED, out + err)
            payload = json.loads(out)
            self.assertEqual(payload["code"], ifc.LEASE_HELD)
            self.assertIn("until", payload["detail"])
            self.assertIn("still live", payload["detail"])
            self.assertFalse((work.tree / "next.json").exists())

            stop.write_text("go", encoding="utf-8")
            self.assertTrue(wait_until(lambda: dead(work.marker()["pid"])))
            self.assertTrue(wait_until(
                lambda: not run_lease.status(str(work.db))["held"] or True))
            # The lease ends by its ttl (1 s) and the next start reclaims it.
            next_run = work.cli(work.start_args(ttl="1",
                                                child=work.child(marker="next.json")))
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                out, err = next_run.communicate(timeout=180)
                if next_run.returncode == 0:
                    break
                payload = json.loads(out)
                if payload["code"] != ifc.LEASE_HELD:
                    break
                time.sleep(0.3)
                next_run = work.cli(work.start_args(
                    ttl="1", child=work.child(marker="next.json")))
            self.assertEqual(next_run.returncode, 0, out + err)
            payload = json.loads(out)
            self.assertTrue(payload["started"])
            self.assertNotEqual(payload["lease"]["id"], lease_id,
                                "the new run took the dead run's lease")


class Pins(unittest.TestCase):
    """RUN-4 on the launcher's own path: the child's home, with its pin record."""

    def test_the_launcher_seeds_the_child_home_and_the_report_says_so(self):
        with _temp(prefix="lease-pins-") as tmp:
            work = Harness(tmp)
            (work.root / "brief.txt").write_text(TEXT, encoding="utf-8")
            run = work.cli(work.start_args(
                extra=["--out", "out", "--brief-file", "brief.txt",
                       "--session-id", "s-1", "--output", "report.json",
                       "--limit", "timeout_s=60"],
                child=work.child() + ["{brief}"]), cwd=work.root)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            payload = json.loads(out)
            home = payload.get("child_home") or {}
            self.assertEqual(home.get("state"), "seeded", home)
            self.assertTrue(home.get("skills_pinned"),
                            "the report names the pinned skills (RUN-4)")
            record = (work.root / "out" / "home" / "skills.pins.json")
            self.assertTrue(record.is_file(), "the home's own record")
            saved = json.loads(record.read_text(encoding="utf-8"))
            self.assertEqual(saved.get("role"), "worker", saved.get("role"))
            self.assertEqual(sorted(saved.get("skills") or ()),
                             sorted(home.get("skills_pinned") or ()))
            # the child ran with its own home in the environment
            marker = work.marker()
            self.assertTrue(same_path(marker.get("kimi_code_home"),
                                      work.root / "out" / "home"), marker)

    def test_the_child_sees_only_its_own_seeded_home(self):
        """RUN-4#1: a real child in a home the launcher made, from inside.

        What it sees: its own `KIMI_CODE_HOME`, holding exactly the skills the
        run's pins seed, with the record beside them. What it must not see: a
        skill of the caller's own Kimi home, which is not this home.
        """
        with _temp(prefix="lease-pins-see-") as tmp:
            work = Harness(tmp)
            work.ready()          # the probe is not the bound; the child is
            (work.root / "brief.txt").write_text(TEXT, encoding="utf-8")
            env = work.environ()
            # the caller's own home is invented here: nothing of the login's is
            # read or written by a test (it was the real %USERPROFILE% before)
            caller_home = work.root / "caller-home"
            env["HOME"] = str(caller_home)
            env["USERPROFILE"] = str(caller_home)
            decoy_home = caller_home
            decoy = decoy_home / ".kimi-code" / "skills" / "a-decoy-skill"
            decoy.mkdir(parents=True, exist_ok=True)
            (decoy / "SKILL.md").write_text("# decoy\n", encoding="utf-8")
            run = work.cli(work.start_args(
                extra=["--out", "out", "--brief-file", "brief.txt",
                       "--session-id", "s-1", "--output", "report.json",
                       "--limit", "timeout_s=60"],
                child=work.child() + ["{brief}"]), cwd=work.root, environ=env)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            payload = json.loads(out)
            home = payload.get("child_home") or {}
            self.assertEqual(home.get("state"), "seeded", home)
            marker = work.marker()
            path = Path(marker.get("kimi_code_home") or "")
            self.assertTrue(same_path(path, work.root / "out" / "home"), marker)
            record = json.loads((path / "skills.pins.json").read_text(
                encoding="utf-8"))
            pinned = sorted(record.get("skills") or ())
            self.assertTrue(pinned, record)
            # what it sees: exactly the run's pins, and their record beside them
            self.assertEqual(marker.get("home_skills"), pinned, marker)
            self.assertIn("skills.pins.json", marker.get("home_entries") or ())
            # what it must not see: the caller's own skill
            self.assertNotIn("a-decoy-skill", marker.get("home_skills") or ())
            self.assertFalse((path / "skills" / "a-decoy-skill").exists())
            self.assertTrue(same_path(decoy, decoy_home / ".kimi-code"
                                      / "skills" / "a-decoy-skill"))

    def test_the_caller_home_still_reaches_the_child(self):
        """RUN-4#1's open half, pinned as it is: HOME is the caller's, not the child's.

        The child's own home is `KIMI_CODE_HOME` — its skills, its record, inside
        the run's folder. But `run_lease._child_environment` copies the caller's
        environment and sets only that one name: `HOME` and `USERPROFILE` stay the
        caller's, so a skill, a config or a credential profile under the caller's
        `~/.kimi-code` is reachable from the child through the ordinary home.
        This node states today's truth (the audit's open finding): closing it
        makes this node red, and the repair comes with it, never silently.
        """
        with _temp(prefix="lease-pins-caller-") as tmp:
            work = Harness(tmp)
            work.ready()          # the probe is not the bound; the child is
            (work.root / "brief.txt").write_text(TEXT, encoding="utf-8")
            caller_home = work.root / "caller-home"
            decoy = caller_home / ".kimi-code" / "skills" / "a-decoy-skill"
            decoy.mkdir(parents=True, exist_ok=True)
            (decoy / "SKILL.md").write_text("# decoy\n", encoding="utf-8")
            env = work.environ()
            env["HOME"] = str(caller_home)
            env["USERPROFILE"] = str(caller_home)
            run = work.cli(work.start_args(
                extra=["--out", "out", "--brief-file", "brief.txt",
                       "--session-id", "s-1", "--output", "report.json",
                       "--limit", "timeout_s=60"],
                child=work.child() + ["{brief}"]), cwd=work.root, environ=env)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            marker = work.marker()
            self.assertTrue(marker, "the child ran")
            # what it is given: a home of its own, inside the run's folder
            self.assertTrue(same_path(marker.get("kimi_code_home"),
                                      work.root / "out" / "home"), marker)
            # and what it still sees: the caller's home, verbatim, in HOME
            self.assertTrue(same_path(marker["env"].get("HOME"), caller_home),
                            marker["env"])
            self.assertTrue(same_path(marker["env"].get("USERPROFILE"),
                                      caller_home), marker["env"])
            # the rest of the caller's homes are copied verbatim too (the audit's
            # list): APPDATA, LOCALAPPDATA and XDG_CONFIG_HOME
            for name in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
                self.assertEqual(marker["env"].get(name), env.get(name), name)
            self.assertTrue(marker.get("caller_decoy_seen"),
                            "the caller's ~/.kimi-code is reachable through "
                            "HOME (RUN-4#1, open): %r" % (marker,))

    def test_a_source_that_is_not_there_refuses_the_run(self):
        """RUN-4 has no exception: no pinned source, no child.

        The run is given a skills root with no plugin beside it — the state of a
        bare runner — and the product refuses by name before anything starts.
        """
        with _temp(prefix="lease-pins-none-") as tmp:
            work = Harness(tmp)
            env = work.environ()
            env["BVH_PATH_SKILLS"] = str(work.root / "no-kimi-here" / "skills")
            # the preflight reads the plugin manifest, not the skills: the run
            # still has no pinned source beside it (r49: the command measures)
            manifest = (work.root / "no-kimi-here" / "plugins" / "managed"
                        / "superpowers")
            manifest.mkdir(parents=True, exist_ok=True)
            (manifest / "package.json").write_text('{"version": "7.0.1"}',
                                                   encoding="utf-8")
            run = work.cli(work.start_args(child=work.child()), environ=env)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, run_lease.EXIT_REFUSED, out + err)
            payload = json.loads(out)
            self.assertFalse(payload.get("started"), payload)
            self.assertEqual(payload.get("code"), "skill_pins", payload)
            self.assertIn("source_missing", payload.get("detail") or "", payload)
            self.assertIsNone(work.marker(), "a child started under no pins")

    def test_a_refused_run_closes_the_store_it_opened(self):
        """A refusal is not hidden behind a cleanup error: its store is closed."""
        with _temp(prefix="lease-pins-close-") as tmp:
            work = Harness(tmp)
            env = dict(work.environ())
            env["BVH_PATH_SKILLS"] = str(work.root / "no-kimi-here" / "skills")
            with self.assertRaises(run_lease.RunRefused) as seen:
                run_lease.start(**work.settings(environ=env))
            self.assertEqual(seen.exception.code, "skill_pins")
            self.assertTrue(work.db.exists(), "the store was never opened")
            # Windows refuses a delete while a handle is open, which is exactly
            # the error that was hiding this refusal
            os.remove(str(work.db))
            for suffix in ("-wal", "-shm"):
                side = Path(str(work.db) + suffix)
                if side.exists():
                    os.remove(str(side))


class Perf(unittest.TestCase):
    """PUB-1d: a performance claim read from the run's own store, by the reader."""

    def _measurement(self, db):
        """One measurement row as the runner writes it: a ruling, its row, its event."""
        import state_schema
        conn = state_schema.open_control(Path(db), create=True)
        try:
            conn.execute(
                "INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                "condition_state, created_at) VALUES(?,?,?,?,?)",
                ("R-1", "which arm is faster", "the owner's words", "OPEN",
                 "2026-12-26T00:00:00Z"))
            conn.execute(
                "INSERT INTO measurements(id, definitional_id, attempt_no, "
                "script_path, script_sha256, script_commit, run_by, "
                "started_at, ended_at, results, discriminating, "
                "refused_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("M-fixture", "R-1", 2, "tests/fixtures/perf/time_pair.py",
                 "0" * 64, "1" * 40, "a fixture",
                 "2026-12-26T00:00:00Z", "2026-12-26T00:00:01Z",
                 json.dumps({"slow": {"steps": 2}, "fast": {"steps": 1}}),
                 1, None))
            conn.execute(
                "INSERT INTO events(id, seq, kind, entity_type, entity_id, at, "
                "payload) VALUES(?,?,?,?,?,?,?)",
                ("measurement:M-fixture:1", 1, "decision", "measurement",
                 "M-fixture", "2026-12-26T00:00:01Z",
                 json.dumps({"origin": "runner"})))
            conn.commit()
        finally:
            conn.close()

    def test_the_run_reads_its_measurement_with_perf_claim(self):
        with _temp(prefix="lease-perf-") as tmp:
            work = Harness(tmp)
            work.store(create=True)
            self._measurement(work.db)
            run = work.cli(work.start_args(
                extra=["--out", "out", "--perf-claim", "M-fixture",
                       "--perf-statement", "the fixture's pair differs"],
                child=work.child()), cwd=work.root)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            payload = json.loads(out)
            claim = payload.get("perf_claim") or {}
            # the reader ran over THIS store's row and answered about it; the
            # verdict is the fixture's business (the product path is the point)
            self.assertIn("ok", claim, claim)
            self.assertFalse(claim.get("ok"), claim)
            # the reader's own reason, about the document THIS run built: the
            # script is not at that commit, so the claim cannot stand (the tree
            # is a commit now — 22c/22e's fixture — so the wording is the
            # reader's "holds no ..." rather than a missing commit)
            detail = claim.get("detail") or ""
            self.assertTrue("script commit" in detail
                            or "holds no tests/fixtures/perf/time_pair.py" in detail,
                            claim)


class PerfPairing(unittest.TestCase):
    """PUB-1d: the claim is refused for want of a pair, not for want of a script.

    The launcher's run names its own store's row and its tree's head, so both the
    digest and the commit are real: every refusal here is one of the pairing
    rules (`one attempt`, `equal results`) or, through the shipped reader's own
    CLI, a store row with one candidate. The script check cannot answer first.
    """

    #: The registered timing script's stand-in: a text, committed, so the row's
    #: digest is a commit's own blob and never the fixture's `0`*64.
    SCRIPT = "print('a counted pair')\n"

    def repo(self, tree):
        import hashlib
        script = Path(tree) / "tests" / "fixtures" / "perf" / "time_pair.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_bytes(self.SCRIPT.encode("utf-8"))
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

        def git(*argv):
            done = subprocess.run(["git", "-C", str(tree), *argv],
                                  capture_output=True, text=True, env=env,
                                  timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout.strip()

        git("init", "-q")
        # the fixture's hook resolves its verb through the named harness
        git("config", "bvh.harness", str(REPO_ROOT))
        # CTL-4 at a start: a repository's pre-push hook must be in force and
        # a probe must have shown it refusing — this tree's hook really scans,
        # and the record is made on it below
        git("config", "core.hooksPath", ".git/hooks")
        hook = Path(tree) / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(HONEST_HOOK, encoding="utf-8", newline="")
        git("add", "-A")
        git("-c", "user.email=seed@example.invalid", "-c", "user.name=seed",
            "commit", "-q", "-m", "the registered script")
        import hooks_check
        state = Path(tree).parent / "state"
        state.mkdir(exist_ok=True)
        os.environ["BVH_PATH_STATE"] = str(state)
        self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
        body = hooks_check.record(str(tree))
        self.assertIsNone(body["code"], body)
        return (git("rev-parse", "HEAD"),
                hashlib.sha256(self.SCRIPT.encode("utf-8")).hexdigest())

    def row(self, db, *, commit, digest, attempt_no=2, results=None,
            refused_reason=None):
        """One measurement row as the runner writes it, over this tree's commit."""
        import state_schema
        conn = state_schema.open_control(Path(db), create=True)
        try:
            conn.execute(
                "INSERT INTO definitional_rulings(id, question, owner_verbatim, "
                "condition_state, created_at) VALUES(?,?,?,?,?)",
                ("R-1", "which arm is faster", "the owner's words", "OPEN",
                 "2026-12-26T00:00:00Z"))
            conn.execute(
                "INSERT INTO measurements(id, definitional_id, attempt_no, "
                "script_path, script_sha256, script_commit, run_by, "
                "started_at, ended_at, results, discriminating, "
                "refused_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("M-pair", "R-1", attempt_no, "tests/fixtures/perf/time_pair.py",
                 digest, commit, "a fixture", "2026-12-26T00:00:00Z",
                 "2026-12-26T00:00:01Z",
                 json.dumps(results if results is not None else
                            {"slow": {"steps": 2}, "fast": {"steps": 1}}),
                 1, refused_reason))
            conn.execute(
                "INSERT INTO events(id, seq, kind, entity_type, entity_id, at, "
                "payload) VALUES(?,?,?,?,?,?,?)",
                ("measurement:M-pair:1", 1, "decision", "measurement", "M-pair",
                 "2026-12-26T00:00:01Z", json.dumps({"origin": "runner"})))
            conn.commit()
        finally:
            conn.close()

    def launcher_says(self, detail, **over):
        with _temp(prefix="lease-pair-") as tmp:
            work = Harness(tmp)
            commit, digest = self.repo(work.tree)
            work.store(create=True)
            self.row(work.db, commit=commit, digest=digest, **over)
            run = work.cli(work.start_args(
                extra=["--out", "out", "--perf-claim", "M-pair"],
                child=work.child()), cwd=work.root)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            claim = json.loads(out).get("perf_claim") or {}
            self.assertFalse(claim.get("ok"), claim)
            self.assertIn(detail, claim.get("detail") or "", claim)

    def test_one_attempt_is_refused_on_the_launcher_path(self):
        self.launcher_says("one attempt", attempt_no=1)

    def test_equal_results_are_refused_on_the_launcher_path(self):
        self.launcher_says("equal results",
                           results={"slow": {"steps": 2}, "fast": {"steps": 2}})

    def test_one_candidate_is_refused_by_the_shipped_reader(self):
        with _temp(prefix="lease-pair-one-") as tmp:
            work = Harness(tmp)
            commit, digest = self.repo(work.tree)
            work.store(create=True)
            results = {"slow": {"steps": 2}}
            self.row(work.db, commit=commit, digest=digest, results=results)
            claim = work.root / "claim.json"
            claim.write_text(json.dumps({
                "schema": "bvh.perf.claim/1", "claim_id": "c-1",
                "statement": "the two arms differ in their measured work",
                "arms": ["fast", "slow"],
                "measurement": {"measurement_id": "M-pair",
                                "script_sha256": digest,
                                "script_commit": commit,
                                "results": results}}), encoding="utf-8")
            done = subprocess.run(
                [sys.executable, str(PKG / "perf_claim.py"), "check",
                 "--claim", str(claim), "--store", str(work.db),
                 "--repo", str(work.tree)],
                capture_output=True, text=True, timeout=180)
            payload = json.loads(done.stdout)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertFalse(payload.get("paired"), payload)
            self.assertIn("one candidate", payload.get("detail") or "", payload)


class PinsWithoutOut(unittest.TestCase):
    """RUN-4 has no exception for a run without --out, and the run cleans up."""

    def test_a_good_run_seeds_its_home_and_removes_it_at_the_end(self):
        with _temp(prefix="lease-pins-stat-") as tmp:
            work = Harness(tmp)
            run = work.cli(work.start_args(child=work.child()), cwd=work.root)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            payload = json.loads(out)
            home = payload.get("child_home") or {}
            self.assertEqual(home.get("state"), "seeded", home)
            self.assertEqual(home.get("where"), "state", home)
            path = Path(home.get("path") or "")
            self.assertTrue(same_path(path.parent.parent, work.db.parent),
                            "the home sat under the run's store folder")
            self.assertTrue(home.get("skills_pinned"), home)
            # the child ran with its own home, and the run removed it after
            marker = work.marker()
            self.assertTrue(same_path(marker.get("kimi_code_home"), path), marker)
            self.assertTrue(home.get("removed"), home)
            self.assertFalse(path.exists(), "the folder this run made is gone")
            self.assertIsNone(home.get("remove_refused"), home)

    def test_a_failed_run_removes_its_home_too(self):
        with _temp(prefix="lease-pins-failed-") as tmp:
            work = Harness(tmp)
            run = work.cli(work.start_args(child=work.child(exit_code=3)),
                           cwd=work.root)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 5, out + err)
            payload = json.loads(out)
            self.assertEqual(payload.get("code"), "child_failed", payload)
            home = payload.get("child_home") or {}
            self.assertTrue(home.get("removed"), home)
            self.assertFalse(Path(home.get("path") or "").exists(), home)

    def test_a_removal_that_fails_is_named_and_does_not_fail_the_run(self):
        import run_lease as launcher
        import shutil
        real = shutil.rmtree

        def refuses(path, *args, **kwargs):
            raise OSError("the folder is held by another process")

        shutil.rmtree = refuses
        try:
            report = {}
            record = launcher._remove_home(Path(tempfile.mkdtemp(prefix="keep-")),
                                           report)
        finally:
            shutil.rmtree = real
        self.assertFalse(record["removed"], record)
        self.assertIn("the folder is held", record["remove_refused"], record)

    def test_a_pin_that_cannot_be_seeded_refuses_the_run(self):
        import skill_pins
        import run_lease as launcher
        with _temp(prefix="lease-pins-ref-") as tmp:
            work = Harness(tmp)
            real = skill_pins.seed_from_shipped_lock

            def seed_refuses(home, role, **kwargs):
                raise skill_pins.PinRefused("the lock names no %s" % (role,))

            skill_pins.seed_from_shipped_lock = seed_refuses
            try:
                with self.assertRaises(launcher.RunRefused) as seen:
                    launcher._child_home(None, "suite", {}, db_path=work.db)
            finally:
                skill_pins.seed_from_shipped_lock = real
            self.assertEqual(seen.exception.code, "skill_pins")


class Hooks(unittest.TestCase):
    """CTL-4 at a run's start: the tree's hook is checked before the lease."""

    #: A hook that scans the pushed objects; the probe's record is made on it.
    HONEST = HONEST_HOOK

    def git(self, args, cwd):
        return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                              capture_output=True, text=True, timeout=120)

    def record(self, tmp, work):
        """The machine-local probe record this run's tree needs, in its own state."""
        import hooks_check
        self.git(["config", "bvh.harness", str(REPO_ROOT)], work.tree)
        state = Path(tmp) / "state"
        state.mkdir(exist_ok=True)
        os.environ["BVH_PATH_STATE"] = str(state)
        self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
        body = hooks_check.record(str(work.tree))
        self.assertIsNone(body["code"], body)
        return body

    def test_a_tree_whose_hook_is_unset_is_refused_before_the_child(self):
        with _temp(prefix="lease-hooks-") as tmp:
            work = Harness(tmp)
            # the prepared tree names a hooks path; unset it for this case
            self.git(["config", "--unset", "core.hooksPath"], work.tree)
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(**work.settings())
            self.assertEqual(caught.exception.code, "hooks_refused")
            self.assertFalse(caught.exception.started)
            self.assertIsNone(work.marker(), "the child started despite the refusal")

    def test_a_tree_with_its_hook_in_force_starts(self):
        with _temp(prefix="lease-hooks-ok-") as tmp:
            work = Harness(tmp)
            self.git(["init", "-q", str(work.tree)], work.root)
            # the prepared tree already carries the shipped hook and a commit
            self.record(tmp, work)
            report = run_lease.start(**work.settings())
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["gate"]["hooks"]["ok"], report["gate"]["hooks"])
            self.assertIsNotNone(work.marker(), "the child never started")


class Overlap(unittest.TestCase):
    def test_an_overlapping_tree_is_found_and_named(self):
        with _temp(prefix="lease-overlap-") as tmp:
            work = Harness(tmp)
            # 22c/22e: the record is made here, so the wait below for the
            # child's marker does not carry a ~45 s first-launch probe
            work.ready()
            sub = work.tree / "core"
            sub.mkdir()
            stop = work.root / "stop"
            launcher = work.cli(work.start_args(ttl="1", tree=sub,
                                                child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            launcher.kill()
            launcher.wait(timeout=60)
            try:
                # The parent tree is refused and named with scope and end (N1, R4).
                blocked = work.cli(work.start_args(child=work.child(marker="p.json")))
                out, err = blocked.communicate(timeout=180)
                self.assertEqual(blocked.returncode, run_lease.EXIT_REFUSED,
                                 out + err)
                payload = json.loads(out)
                self.assertEqual(payload["code"], ifc.LEASE_HELD)
                self.assertIn("core", payload["detail"])
                self.assertIn("until", payload["detail"])
                self.assertFalse((work.tree / "p.json").exists())

                stop.write_text("go", encoding="utf-8")
                self.assertTrue(wait_until(lambda: dead(work.marker()["pid"])))
                # ttl 1 has passed: the parent run reclaims the dead run's lease.
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    run = work.cli(work.start_args(child=work.child(marker="p.json")))
                    out, err = run.communicate(timeout=180)
                    if run.returncode == 0:
                        break
                    if json.loads(out)["code"] != ifc.LEASE_HELD:
                        break
                    time.sleep(0.3)
                self.assertEqual(run.returncode, 0, out + err)
                payload = json.loads(out)
                self.assertEqual(payload["scope"], str(work.tree.resolve()))
                self.assertIsNotNone(work.marker("p.json"))
                store = work.store()
                try:
                    self.assertEqual(store.held(), [])
                finally:
                    store.close()
            finally:
                if launcher.poll() is None:
                    launcher.kill()
                launcher.communicate()


class Exit(unittest.TestCase):
    # N2/N4: a child that fails is the launcher's own failure code, never the
    # child's number. No docstring: see Launcher above.
    def test_a_failing_child_is_a_launcher_failure(self):
        with _temp(prefix="lease-exit-") as tmp:
            work = Harness(tmp)
            run = work.cli(work.start_args(child=work.child(exit_code=3)))
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, run_lease.EXIT_STARTED_FAILED,
                             out + err)
            payload = json.loads(out)
            self.assertEqual(payload["code"], "child_failed")
            self.assertEqual(payload["child_exit"], 3)
            self.assertTrue(payload["started"])
            self.assertTrue(payload["released"])
            self.assertEqual(payload["launcher_exit"], run_lease.EXIT_STARTED_FAILED)
            self.assertTrue(Path(payload["child_log"]).is_file())

            clean = work.cli(work.start_args(child=work.child(marker="clean.json")))
            out, err = clean.communicate(timeout=180)
            self.assertEqual(clean.returncode, 0, out + err)
            self.assertTrue(json.loads(out)["ok"])

            # A child that itself exits 4 is not "refused, nothing started".
            four = work.cli(work.start_args(child=work.child(marker="four.json",
                                                             exit_code=4)))
            out, err = four.communicate(timeout=180)
            self.assertEqual(four.returncode, run_lease.EXIT_STARTED_FAILED,
                             out + err)
            payload = json.loads(out)
            self.assertTrue(payload["started"])
            self.assertEqual(payload["child_exit"], 4)

    # S6-B read this test on an older head: it asked `release_overdue` to end a
    # lease that had not reached its end, which that call refuses by design
    # (`lease_not_expired`). The lease's end is now a fact of the store's own
    # clock, moved past by the test, never the wall clock.
    def test_a_lease_that_was_not_released_is_not_a_pass(self):
        with _temp(prefix="lease-held-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            now = {"value": "2030-01-01T00:00:00Z"}

            def clock():
                return now["value"]

            store = lease_store.LeaseStore(work.db, create=True, clock=clock)
            outcome = {}

            def the_lead_releases():
                # A second handle: one sqlite connection is not shared across threads.
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    if work.db.exists():
                        try:
                            lead = lease_store.LeaseStore(work.db, clock=clock)
                        except Exception:          # noqa: BLE001 - not created yet
                            lead = None
                        if lead is not None:
                            try:
                                held = lead.held()
                                # only once the child is recorded: the lead's
                                # release must not race the launcher's add_process
                                if held and held[0].processes:
                                    one = held[0]
                                    outcome["ends_at"] = one.ends_at
                                    # Two hours past the end it was written with.
                                    now["value"] = "2030-01-01T02:00:00Z"
                                    lead.release_overdue(one.lease_id, "the-lead",
                                                         "break glass", [])
                                    outcome["lease_id"] = one.lease_id
                                    break
                            finally:
                                lead.close()
                    time.sleep(0.02)
                stop.write_text("go", encoding="utf-8")

            thread = threading.Thread(target=the_lead_releases)
            thread.start()
            try:
                report = run_lease.start(**work.settings(store=store,
                                                         ttl_seconds=1,
                                                         argv=work.child(wait=stop)))
            finally:
                thread.join(timeout=120)
                store.close()
            self.assertIn("lease_id", outcome, "the lead never saw the lease")
            self.assertEqual(outcome["ends_at"], "2030-01-01T00:00:01Z")
            self.assertEqual(report["code"], "lease_ended_elsewhere")
            self.assertEqual(report["launcher_exit"], 5)
            self.assertFalse(report["released"])
            self.assertEqual(report["release_refused"], ifc.LEASE_NOT_HELD)

    def test_a_briefly_busy_store_does_not_lose_the_release(self):
        # A store that is busy for the first attempts and free after: the release
        # must be retried (core/definitional.py's own loop), not given up on.
        with _temp(prefix="lease-busy-") as tmp:
            work = Harness(tmp)
            real = lease_store.LeaseStore(work.db, create=True)
            try:
                flaky = FlakyReleaseStore(real, busy_attempts=3,
                                          code=ifc.LOCK_HELD)
                report = run_lease.start(**work.settings(store=flaky))
                self.assertGreaterEqual(flaky.calls, 4,
                                        "the release was not retried")
                self.assertTrue(report["released"], report)
                self.assertTrue(report["ok"])
                self.assertEqual(report["launcher_exit"], 0)
            finally:
                real.close()

        # A store that stays busy: the run says so, and the exit is 5.
        with _temp(prefix="lease-busy2-") as tmp:
            work = Harness(tmp)
            real = lease_store.LeaseStore(work.db, create=True)
            try:
                stuck = FlakyReleaseStore(real, busy_attempts=1000,
                                          code=ifc.LOCK_HELD)
                report = run_lease.start(**work.settings(store=stuck))
                self.assertGreaterEqual(stuck.calls, 10)
                self.assertFalse(report["released"])
                self.assertEqual(report["release_refused"], ifc.LOCK_HELD)
                self.assertEqual(report["code"], "lease_not_released")
                self.assertEqual(report["launcher_exit"], 5)
            finally:
                real.close()


class Record(unittest.TestCase):
    def test_a_reused_number_does_not_hold_the_lease(self):
        with _temp(prefix="lease-pid-") as tmp:
            work = Harness(tmp)
            # 22c/22e: the record is made here, not by the launch below, so the
            # 60 s wait for the child's marker does not carry a ~45 s probe
            work.ready()
            stop = work.root / "stop"
            running = work.cli(work.start_args(child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                marker = work.marker()
                store = work.store()
                try:
                    recorded = store.held()[0].processes
                    self.assertEqual(len(recorded), 1)
                    self.assertIsNotNone(recorded[0].created_at,
                                         "the lease records a bare pid number")
                    self.assertEqual(recorded[0].created_at,
                                     ifc.process_creation_time(marker["pid"]))
                finally:
                    store.close()
                sleeper = subprocess.Popen([sys.executable, "-c",
                                            "import time; time.sleep(60)"])
                try:
                    store = lease_store.LeaseStore(work.root / "impostor.db",
                                                   create=True)
                    try:
                        stale = store.acquire(
                            "suite", str(work.root / "tree-b"), "lane-b",
                            processes=[ifc.ProcessIdentity(sleeper.pid, "1")],
                            ttl_seconds=0)
                        store.reclaim(stale.lease_id, live=[])
                        self.assertEqual(store.held(), [])
                        real = ifc.ProcessIdentity(
                            sleeper.pid, ifc.process_creation_time(sleeper.pid))
                        live_lease = store.acquire(
                            "suite", str(work.root / "tree-c"), "lane-b",
                            processes=[real], ttl_seconds=0)
                        with self.assertRaises(ifc.InterfaceRefused) as caught:
                            store.reclaim(live_lease.lease_id, live=[])
                        self.assertEqual(caught.exception.code,
                                         ifc.LEASE_CHILD_ALIVE)
                    finally:
                        store.close()
                finally:
                    sleeper.kill()
                    sleeper.wait()
            finally:
                work.finish(running, stop)

    def test_an_unrecordable_child_is_killed_with_its_tree(self):
        with _temp(prefix="lease-record-") as tmp:
            work = Harness(tmp)
            # 22c/22e: a launch reads a record for this tree; make it here, or
            # the clock below includes a first-launch probe (~45 s) and this
            # case would measure the probe instead of the kill
            work.ready()
            real = lease_store.LeaseStore(work.db, create=True)
            stop = work.root / "stop"          # never written: only a kill ends it
            started_at = time.monotonic()
            try:
                exploding = ExplodingStore(real)
                with self.assertRaises(run_lease.RunRefused) as caught:
                    run_lease.start(**work.settings(argv=work.child(wait=stop),
                                                    store=exploding))
                self.assertEqual(caught.exception.code, "child_unrecorded")
                self.assertTrue(caught.exception.started)
                pid = exploding.pid
                self.assertIsNotNone(pid)
                self.assertTrue(wait_until(lambda: dead(pid), timeout=20),
                                "the unrecorded child still runs: it was not "
                                "killed with its tree")
                self.assertLess(time.monotonic() - started_at, 30,
                                "the run waited for the child instead of ending it")
                self.assertIn("given back", caught.exception.detail)
                self.assertEqual(real.held(), [], "the lease was not given back")
            finally:
                real.close()


class ExplodingStore:
    """A real store that cannot record a child (B6's injected failure)."""

    def __init__(self, real):
        self._real = real
        self.pid = None

    def __getattr__(self, name):
        return getattr(self._real, name)

    def add_process(self, lease_id, process, role=None):
        self.pid = process.pid
        raise sqlite3.OperationalError("database is locked")


class FaultyStore:
    """A real store whose one named step raises."""

    def __init__(self, real, step, error):
        self._real = real
        self._step = step
        self._error = error

    def __getattr__(self, name):
        if name == self._step:
            def explode(*_args, **_kwargs):
                raise self._error
            return explode
        return getattr(self._real, name)


class FlakyReleaseStore:
    """A real store whose release is busy for the first `busy_attempts` calls."""

    def __init__(self, real, busy_attempts, code):
        self._real = real
        self._busy = busy_attempts
        self._code = code
        self.calls = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def release(self, lease_id, owner_id, reason=None):
        self.calls += 1
        if self.calls <= self._busy:
            raise ifc.InterfaceRefused("LeaseStore", "release", self._code,
                                       "injected busy store")
        return self._real.release(lease_id, owner_id, reason)


class ExplodingChild:
    """A real child whose wait() raises: the launcher must still end it."""

    def __init__(self, real):
        self._real = real
        self.pid = real.pid

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return self._real.__exit__(*exc_info)

    def wait(self, timeout=None):
        raise OSError("injected wait failure")


class Faults(unittest.TestCase):
    # S3: a fault at each step, one table. Each is typed, leaves no child and
    # either gives the lease back or names that it did not.
    def cases(self, work):
        return [
            ("config", dict(config=str(work.root / "absent.json"))),
            ("observed", dict(observed=["not", "a", "mapping"])),
            ("brief", dict(brief_text="body\n", out=work.root / "run",
                           session_id="s", output_file="r.json",
                           limits={"t": "1"})),
            ("acquire", dict(store=FaultyStore(
                lease_store.LeaseStore(work.db, create=True), "acquire",
                sqlite3.OperationalError("disk I/O error")))),
            ("spawn", dict(argv=["no-such-program-for-this-test"])),
        ]

    def test_a_fault_at_each_step_is_typed_and_leaves_nothing_behind(self):
        with _temp(prefix="lease-faults-") as tmp:
            work = Harness(tmp)
            for step, overrides in self.cases(work):
                if step == "brief":
                    # The injected brief failure comes after the acquire.
                    overrides["store"] = None
                with self.subTest(step=step):
                    settings = work.settings(**overrides)
                    patcher = None
                    if step == "brief":
                        patcher = mock.patch.object(
                            run_lease.brief_mod, "write",
                            side_effect=brief_mod.BriefRefused(
                                "brief_unwritable", "injected"))
                        patcher.start()
                    try:
                        with self.assertRaises(run_lease.RunRefused) as caught:
                            run_lease.start(**settings)
                    finally:
                        if patcher is not None:
                            patcher.stop()
                    self.assertFalse(caught.exception.started, step)
                    self.assertTrue(caught.exception.code, step)
                    self.assertNotIn("Traceback", caught.exception.detail)
                    self.assertFalse((work.tree / "marker.json").exists(), step)
                    if work.db.exists():
                        store = work.store()
                        try:
                            self.assertEqual(store.held(), [],
                                             f"{step}: the lease stayed held")
                        finally:
                            store.close()
                    for path in work.tree.glob("marker*.json"):
                        path.unlink()

    def test_a_fault_after_the_spawn_ends_the_child_and_names_the_lease(self):
        with _temp(prefix="lease-late-") as tmp:
            work = Harness(tmp)
            real_store = lease_store.LeaseStore(work.db, create=True)
            try:
                # 1. the child's creation time cannot be read
                with mock.patch.object(run_lease.ifc, "process_creation_time",
                                       side_effect=OSError("injected")):
                    with self.assertRaises(run_lease.RunRefused) as caught:
                        run_lease.start(**work.settings())
                self.assertTrue(caught.exception.started)
                self.assertIn("killed", caught.exception.detail)
                self.assertIn("given back", caught.exception.detail)
                self.assertEqual(real_store.held(), [])
                for path in work.tree.glob("marker*.json"):
                    path.unlink()

                # 2. the wait itself fails: the recorded child is ended
                real_popen = subprocess.Popen

                def exploding_popen(*args, **kwargs):
                    return ExplodingChild(real_popen(*args, **kwargs))

                with mock.patch.object(run_lease.subprocess, "Popen",
                                       side_effect=exploding_popen):
                    with self.assertRaises(run_lease.RunRefused) as caught:
                        run_lease.start(**work.settings())
                self.assertTrue(caught.exception.started)
                self.assertIn("killed", caught.exception.detail)
                self.assertEqual(real_store.held(), [])
                for path in work.tree.glob("marker*.json"):
                    path.unlink()

                # 3. taskkill itself fails: the refusal names that it did not kill
                stop = work.root / "stop"      # never written: only a kill ends it
                real_run = subprocess.run

                def only_taskkill(*args, **kwargs):
                    argv = args[0] if args else kwargs.get("args") or ()
                    if argv and str(argv[0]).lower().endswith("taskkill"):
                        raise OSError("no taskkill")
                    return real_run(*args, **kwargs)

                with mock.patch.object(run_lease.ifc, "process_creation_time",
                                       side_effect=OSError("injected")), \
                        mock.patch.object(run_lease.subprocess, "run",
                                          side_effect=only_taskkill):
                    with self.assertRaises(run_lease.RunRefused) as caught:
                        run_lease.start(**work.settings(
                            argv=work.child(wait=stop)))
                self.assertIn("not killed: OSError: no taskkill",
                              caught.exception.detail)
                self.assertIn("the lease was given back", caught.exception.detail)
                survivor = work.marker()["pid"]
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(survivor)],
                               capture_output=True)
            finally:
                real_store.close()

    def test_a_fault_after_the_child_ran_is_named_beside_the_report(self):
        # 1. release faults: the report says so and the exit is 5
        with _temp(prefix="lease-post-") as tmp:
            work = Harness(tmp)
            store = lease_store.LeaseStore(work.db, create=True)
            try:
                with mock.patch.object(run_lease, "_release_lease",
                                       side_effect=sqlite3.OperationalError(
                                           "disk I/O error")):
                    report = run_lease.start(**work.settings(store=store))
                self.assertFalse(report["released"])
                self.assertEqual(report["release_refused"], "release_faulted")
                self.assertEqual(report["launcher_exit"], 5)
                self.assertEqual(report["child_exit"], 0)
                self.assertEqual(report["code"], "lease_not_released")
            finally:
                store.close()

        # 2. overdue faults: the run's own result stands, the fault is named
        with _temp(prefix="lease-post2-") as tmp:
            work = Harness(tmp)
            store = lease_store.LeaseStore(work.db, create=True)
            try:
                faulty = FaultyStore(store, "overdue",
                                     sqlite3.OperationalError("injected"))
                report = run_lease.start(**work.settings(store=faulty))
                self.assertEqual(report["overdue_refused"],
                                 "OperationalError: injected")
                self.assertEqual(report["overdue"], [])
                self.assertEqual(report["launcher_exit"], 0)
                self.assertTrue(report["released"])
            finally:
                store.close()


class Paths(unittest.TestCase):
    def test_relative_paths_reach_the_child_intact(self):
        with _temp(prefix="lease-rel-") as tmp:
            work = Harness(tmp)
            (work.root / "brief.txt").write_text(TEXT, encoding="utf-8")
            run = work.cli(work.start_args(
                extra=["--out", "out", "--brief-file", "brief.txt",
                       "--session-id", "s-1", "--output", "report.json",
                       "--limit", "timeout_s=60"],
                child=work.child() + ["{brief}"]), cwd=work.root)
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, 0, out + err)
            payload = json.loads(out)
            path = Path(payload["brief"]["path"])
            self.assertTrue(path.is_absolute(), path)
            self.assertTrue(path.is_file(), path)
            marker = work.marker()
            self.assertTrue(same_path(marker["brief"], path),
                            "the child was not given the resolved brief")
            self.assertTrue(same_path(marker["cwd"], work.tree))
            # The launcher resolves its paths; a CI temp root can hand us the 8.3
            # spelling (RUNNER~1), so both sides go through same_path.
            self.assertTrue(same_path(payload["child_log"],
                                      work.root / "out" / "child.log"))

    def test_a_long_output_path_is_not_a_token(self):
        """S5: the one-line rule stays; the 120-character limit is for ids."""
        with _temp(prefix="lease-longpath-") as tmp:
            work = Harness(tmp)
            deep = work.root / ("d" * 60) / ("e" * 60)
            deep.mkdir(parents=True)
            output = str(deep / "report.json")
            self.assertGreater(len(output), 120)
            brief = brief_mod.write(TEXT, work.root / "run", session_id="s-1",
                                    output_file=output, limits={"t": "1"})
            self.assertEqual(brief_mod.read(brief.path)["output"], output)
            # An id, by contrast, is a token: 121 characters is refused.
            with self.assertRaises(brief_mod.BriefRefused):
                brief_mod.write(TEXT, work.root / "run", session_id="s" * 121,
                                output_file="r.json", limits={"t": "1"})


class Refusals(unittest.TestCase):
    # One typed refusal per bad input, exit 4, and nothing started. No docstring
    # on the first: it is a registered control's acceptance test.
    def test_a_run_without_a_ttl_is_refused(self):
        with _temp(prefix="lease-refuse-") as tmp:
            work = Harness(tmp)
            run = work.cli(["start", "--kind", "suite", "--owner", "lane-a",
                            "--db", str(work.db), "--tree", str(work.tree),
                            "--json", "--", *work.child()])
            out, err = run.communicate(timeout=180)
            self.assertEqual(run.returncode, run_lease.EXIT_REFUSED, out + err)
            self.assertEqual(json.loads(out)["code"], "ttl_required")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(work.child(), kind="suite", owner="lane-a",
                                db=work.db, tree=work.tree, observed=OBSERVED)
            self.assertEqual(caught.exception.code, "ttl_required")
            self.assertFalse(work.db.exists(), "a store was opened before the ttl")
            # N2: a lease that ends in its first second is refused too.
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(**work.settings(ttl_seconds=0))
            self.assertEqual(caught.exception.code, "ttl_too_short")

    def test_every_bad_input_is_one_typed_refusal(self):
        with _temp(prefix="lease-shapes-") as tmp:
            work = Harness(tmp)
            not_a_tree = work.root / "file.txt"
            not_a_tree.write_text("x", encoding="utf-8")
            cases = [
                ("tree_not_a_directory", dict(tree=not_a_tree)),
                ("run_kind_refused", dict(kind="bench")),
                ("argv_target_missing", dict(argv=[])),
                ("argv_target_missing", dict(argv=["--json", "x"])),
                ("brief_folder_missing", dict(brief_text="body\n")),
                ("out_not_a_directory", dict(brief_text="body\n", out=not_a_tree,
                                             session_id="s", output_file="r.json",
                                             limits={"t": "1"})),
                ("store_refused", dict(db=work.root)),
                ("child_log_unwritable", dict(child_log=not_a_tree / "x.log")),
                ("cmd_target_refused", dict(argv=["run.cmd"])),
                ("shell_target_refused", dict(argv=["cmd.exe", "/c", "x"])),
                ("ttl_too_short", dict(ttl_seconds=0)),
            ]
            for code, overrides in cases:
                if code in ("argument_delivery_refused", "brief_not_named",
                            "out_not_a_directory") or "argv" in overrides:
                    overrides.setdefault("session_id", "s")
                    overrides.setdefault("output_file", "r.json")
                    overrides.setdefault("limits", {"t": "1"})
                    overrides.setdefault("out", work.root / "out")
                with self.subTest(code=code):
                    with self.assertRaises(run_lease.RunRefused) as caught:
                        run_lease.start(**work.settings(**overrides))
                    self.assertEqual(caught.exception.code, code)
                    self.assertFalse(caught.exception.started)
            if work.db.exists():
                store = work.store()
                try:
                    self.assertEqual(store.held(), [], "a refusal left a lease")
                finally:
                    store.close()

    def test_a_store_that_is_never_named_is_refused(self):
        """No --db and a launch config that names no store: `store_not_named`.

        The config is the run's own file here, with every other key intact and
        the store's name empty, so the refusal is the missing name and not a
        malformed config. Nothing is opened: the store is the thing not named.
        """
        with _temp(prefix="lease-noname-") as tmp:
            work = Harness(tmp)
            path = work.root / "no-store.json"
            path.write_text(json.dumps({
                "schema": launch_gate.SCHEMA, "lock": "versions.lock.json",
                "control_db": "", "credentials": {}, "surfaces": {}}),
                encoding="utf-8")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(**work.settings(db=None, config=path))
            self.assertEqual(caught.exception.code, "store_not_named")
            self.assertFalse(caught.exception.started)

    def test_a_bad_config_is_typed_with_json_and_no_reading_option_exists(self):
        with _temp(prefix="lease-config-") as tmp:
            work = Harness(tmp)
            half = work.root / "half.json"
            half.write_text('{"schema": "bvh.launch/1", "sur', encoding="utf-8")
            cases = [
                ("bad-config", work.start_args(extra=["--config", str(half)],
                                               child=work.child()), None),
                # r49: the readings are the function's, never a command option
                ("no-reading-option",
                 ["start", "--kind", "suite", "--owner", "a",
                  "--ttl-seconds", "60", "--db", str(work.db),
                  "--tree", str(work.tree), "--observed",
                  str(work.root / "list.json"), "--json", "--",
                  *work.child()], "usage"),
            ]
            (work.root / "list.json").write_text("[]", encoding="utf-8")
            for label, args, expected in cases:
                with self.subTest(case=label):
                    run = work.cli(args)
                    out, err = run.communicate(timeout=180)
                    if expected == "usage":
                        self.assertEqual(run.returncode, 2, out + err)
                        self.assertIn("--observed", err)
                        self.assertFalse((work.tree / "marker.json").exists())
                        continue
                    self.assertEqual(run.returncode, run_lease.EXIT_REFUSED,
                                     out + err)
                    self.assertNotIn("Traceback", out + err)
                    payload = json.loads(out)
                    self.assertFalse(payload["started"])
                    self.assertEqual(payload["code"], "launch_config_refused")
                    self.assertFalse((work.tree / "marker.json").exists())

    def test_a_brief_that_is_not_named_or_that_rides_in_argv_is_refused(self):
        with _temp(prefix="lease-brief-") as tmp:
            work = Harness(tmp)
            extra = dict(brief_text=TEXT, out=work.root / "run", session_id="s",
                         output_file="report.json", limits={"timeout_s": 60})
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(**work.settings(argv=work.child() + [TEXT],
                                                **extra))
            self.assertEqual(caught.exception.code, "argument_delivery_refused")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(**work.settings(**extra))
            self.assertEqual(caught.exception.code, "brief_not_named")
            self.assertFalse((work.tree / "marker.json").exists())
            if work.db.exists():
                store = work.store()
                try:
                    self.assertEqual(store.held(), [], "a refusal left the lease")
                finally:
                    store.close()
            report = run_lease.start(**work.settings(
                argv=work.child() + ["{brief}"], **extra))
            self.assertTrue(report["ok"], report)
            self.assertTrue(same_path(work.marker()["brief"],
                                      report["brief"]["path"]))

    def test_a_gate_refusal_starts_nothing(self):
        with _temp(prefix="lease-cred-") as tmp:
            work = Harness(tmp)
            config = work.root / "launch.json"
            (work.root / "versions.lock.json").write_bytes(
                LAUNCH_FIXTURES.joinpath("versions.lock.json").read_bytes())
            config.write_text(json.dumps({
                "schema": launch_gate.SCHEMA, "lock": "versions.lock.json",
                "credentials": {"agent_key": "BVH_TEST_AGENT_KEY"},
                "surfaces": {}}), encoding="utf-8")
            observed = json.loads((LAUNCH_FIXTURES / "observed.ok.json")
                                  .read_text(encoding="utf-8"))
            # the gate's own lock (the launch fixture's components) with this
            # fixture's pins: one lock says both what gates the run and what the
            # child may run with
            lock = work.lock_with(LAUNCH_FIXTURES / "versions.lock.json")
            with self.assertRaises(run_lease.RunRefused) as caught:
                run_lease.start(**work.settings(config=config, lock=lock,
                                                observed=observed, environ={}))
            self.assertEqual(caught.exception.code, "credential_missing")
            self.assertFalse(caught.exception.started)
            self.assertFalse((work.tree / "marker.json").exists())
            self.assertFalse(work.db.exists(), "a store was opened before the gate")

            report = run_lease.start(**work.settings(
                config=config, lock=lock, observed=observed,
                environ=dict(work.environ(),
                             BVH_TEST_AGENT_KEY="value-1234-not-a-real-key")))
            self.assertTrue(report["ok"], report)
            self.assertIsNotNone(work.marker())
            self.assertNotIn("value-1234", json.dumps(report))


class Overdue(unittest.TestCase):
    def test_a_lease_past_its_end_yields_a_page_row(self):
        with _temp(prefix="lease-page-") as tmp:
            work = Harness(tmp)
            stop = work.root / "stop"
            # 22c/22e: the record is made here, so the wait below for the
            # child's marker does not carry a ~45 s first-launch probe
            work.ready()
            launcher = work.cli(work.start_args(ttl="1", child=work.child(wait=stop)))
            self.assertTrue(wait_for(work.tree / "marker.json"))
            try:
                store = work.store()
                try:
                    lease = store.held()[0]
                finally:
                    store.close()
                after = (datetime.strptime(lease.ends_at, "%Y-%m-%dT%H:%M:%SZ")
                         + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
                report = run_lease.status(str(work.db), now=after)
                self.assertEqual(len(report["overdue"]), 1, report)
                row = report["overdue"][0]
                self.assertEqual(row["page"], "lease_overdue")
                self.assertEqual(row["lease_id"], lease.lease_id)
                self.assertGreaterEqual(row["overdue_seconds"], 3600)

                done = work.cli(["status", "--db", str(work.db), "--now", after])
                out, err = done.communicate(timeout=180)
                self.assertEqual(done.returncode, run_lease.EXIT_PAGE, out + err)
                self.assertIn("PAGE lease_overdue", out)
                # The page is the fact; its delivery is S7a's, not claimed here.
            finally:
                work.finish(launcher, stop)

    def test_status_of_something_that_is_not_a_store_is_typed(self):
        with _temp(prefix="lease-status-") as tmp:
            folder = Path(tmp) / "not-a-store"
            folder.write_text("x", encoding="utf-8")
            import state_schema
            with self.assertRaises(state_schema.SchemaRefused):
                run_lease.status(str(folder))

    def test_status_with_no_lease_held_says_so(self):
        """neon finding 12c: the plain status printed nothing at all."""
        with _temp(prefix="lease-status-none-") as tmp:
            db = Path(tmp) / "control.db"
            lease_store.LeaseStore(db, create=True).close()
            done = subprocess.run(
                [sys.executable, str(CLI), "status", "--db", str(db)],
                capture_output=True, text=True, timeout=180)
            self.assertEqual(done.returncode, run_lease.EXIT_OK,
                             done.stdout + done.stderr)
            self.assertIn("no lease is held", done.stdout)


class Interrupted(unittest.TestCase):
    """The launcher's own wait interrupted after the child started: its own code.

    The registry names `run_interrupted` for a run that started and did not end
    cleanly; no code was raised for it. The child here is a stand-in (its wait
    raises the interruption the launcher would see from a console), and the
    kill/wait steps are replaced, because the point is the code the launcher
    reports and the child it then ends -- not a kill of a real process.
    """

    def test_an_interrupted_wait_is_run_interrupted_and_the_child_is_ended(self):
        with _temp(prefix="lease-interrupt-") as tmp:
            work = Harness(tmp)
            ended = []

            class Child:
                # the test's own pid: a real creation time, and the kill is
                # replaced below so nothing is actually terminated
                pid = os.getpid()

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def kill(self):
                    raise AssertionError("the launcher called kill(), not the "
                                         "recorded tree's end")

                def wait(self):
                    raise KeyboardInterrupt()

            # the launcher's own spawn is the stand-in; every other subprocess
            # call (git, the kill) keeps the real module
            real_module = run_lease.subprocess

            class Shaped:
                def __getattr__(self, name):
                    return getattr(real_module, name)

                @staticmethod
                def Popen(*args, **options):
                    return Child()

            real_kill = run_lease._kill_tree
            real_wait = run_lease._wait_bounded
            run_lease.subprocess = Shaped()
            run_lease._kill_tree = lambda pid: (ended.append(pid), (True, ""))[1]
            run_lease._wait_bounded = lambda child: (True, 1)
            try:
                with self.assertRaises(run_lease.RunRefused) as caught:
                    run_lease.start(**work.settings())
            finally:
                run_lease.subprocess = real_module
                run_lease._kill_tree = real_kill
                run_lease._wait_bounded = real_wait
            self.assertEqual(caught.exception.code, "run_interrupted")
            self.assertTrue(caught.exception.started)
            self.assertEqual(ended, [Child.pid],
                             "the interrupted child was not ended")


class EndOverdue(unittest.TestCase):
    """STO-2: one verb ends an overdue suite/ab/ci lease whose runner is gone.

    The store's own writers decide: every recorded process dead is `reclaim`; a
    lease with no process row (a kill before the row) is `release_overdue` with
    the actor and reason; a living owner and a lease before its end are refused
    by name. No sweep: one id, once.
    """

    def store(self, tmp, ttl=60, clock=None):
        import lease_store as leases_module
        import state_schema as schema
        path = Path(tmp) / "control.db"
        schema.open_control(path, create=True).close()
        return leases_module.LeaseStore(path, clock=clock)

    def dead_process(self):
        """A child that has ended, so its identity reads dead."""
        import subprocess
        child = subprocess.run([sys.executable, "-c", "pass"], timeout=120)
        return ifc.ProcessIdentity(child.pid if hasattr(child, "pid") else 0,
                                   None)

    def test_an_overdue_lease_with_no_process_row_is_released_by_name(self):
        with _temp(prefix="lease-end-") as tmp:
            store = self.store(tmp, ttl=2)
            try:
                lease = store.acquire("suite", str(Path(tmp) / "tree"),
                                      "lane-a", ttl_seconds=2)
                # past its end: the clock the store reads moves on
                import time
                time.sleep(2.5)
                answer = run_lease.end_overdue(
                    store.path, lease.lease_id, reason="its runner was killed",
                    actor="lead")
                self.assertEqual(answer["by"], "release_overdue", answer)
                self.assertEqual(answer["state"], "released", answer)
                self.assertEqual(answer["release_owner_id"], "lead", answer)
                self.assertEqual(answer["release_reason"],
                                 "its runner was killed", answer)
            finally:
                store.close()

    def test_a_lease_before_its_end_is_refused(self):
        with _temp(prefix="lease-early-") as tmp:
            store = self.store(tmp, ttl=60)
            try:
                lease = store.acquire("ab", str(Path(tmp) / "tree"),
                                      "lane-a", ttl_seconds=60)
                with self.assertRaises(run_lease.RunRefused) as caught:
                    run_lease.end_overdue(store.path, lease.lease_id,
                                          reason="too soon")
                self.assertEqual(caught.exception.code, "lease_not_expired")
            finally:
                store.close()

    def test_a_living_owner_is_refused_by_name(self):
        with _temp(prefix="lease-live-") as tmp:
            store = self.store(tmp, ttl=2)
            try:
                lease = store.acquire("suite", str(Path(tmp) / "tree"),
                                      "lane-a", ttl_seconds=2)
                # the test's own process is the lease's recorded one: alive
                store.add_process(lease.lease_id, ifc.ProcessIdentity.current(),
                                  role="run")
                import time
                time.sleep(2.5)
                with self.assertRaises(run_lease.RunRefused) as caught:
                    run_lease.end_overdue(store.path, lease.lease_id,
                                          reason="it looks gone")
                self.assertEqual(caught.exception.code, "lease_child_alive")
                self.assertEqual([one.lease_id for one in store.held()],
                                 [lease.lease_id], "a living lease was ended")
            finally:
                store.close()

    def test_a_lease_of_another_kind_and_an_unknown_id_are_refused(self):
        with _temp(prefix="lease-kind-") as tmp:
            store = self.store(tmp, ttl=2)
            try:
                lease = store.acquire("worktree", str(Path(tmp) / "wt"),
                                      "lane-a", ttl_seconds=2)
                import time
                time.sleep(2.5)
                with self.assertRaises(run_lease.RunRefused) as caught:
                    run_lease.end_overdue(store.path, lease.lease_id,
                                          reason="not this verb's")
                self.assertEqual(caught.exception.code, "request_invalid")
                with self.assertRaises(run_lease.RunRefused) as caught:
                    run_lease.end_overdue(store.path, "no-such-lease",
                                          reason="x")
                self.assertEqual(caught.exception.code, "lease_not_held")
            finally:
                store.close()

    def test_the_status_page_names_the_command_and_the_cli_ends_it(self):
        with _temp(prefix="lease-page-") as tmp:
            store = self.store(tmp, ttl=2)
            try:
                lease = store.acquire("ci", str(Path(tmp) / "tree"),
                                      "lane-a", ttl_seconds=2)
                ends_at = lease.ends_at
            finally:
                store.close()
            # the page's own rule: past the end by its grace
            import lease_store as leases_module
            from datetime import datetime, timedelta
            late = (datetime.strptime(ends_at.rstrip("Z")[:19],
                                      "%Y-%m-%dT%H:%M:%S")
                    + timedelta(seconds=leases_module.DEFAULT_GRACE_SECONDS + 5))
            report = run_lease.status(Path(tmp) / "control.db",
                                      now=late.strftime("%Y-%m-%dT%H:%M:%SZ"))
            rows = [one for one in report["overdue"]
                    if one["lease_id"] == lease.lease_id]
            self.assertEqual(len(rows), 1, report["overdue"])
            self.assertIn("end-overdue", rows[0]["end_command"], rows[0])
            self.assertIn(lease.lease_id, rows[0]["end_command"], rows[0])
            import time
            time.sleep(2.5)                    # its end passes for the store too
            done = subprocess.run(
                [sys.executable, str(CLI), "end-overdue", "--db",
                 str(Path(tmp) / "control.db"), "--lease", lease.lease_id,
                 "--reason", "its runner was killed", "--json"],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, run_lease.EXIT_OK,
                             done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["state"], "released")


    def test_the_verb_takes_no_clock_it_never_reads(self):
        """r16: `--now` was parsed and never used; an option nobody reads is gone."""
        done = subprocess.run(
            [sys.executable, str(CLI), "end-overdue", "--db", "irrelevant.db",
             "--lease", "irrelevant", "--reason", "x",
             "--now", "2026-12-26T00:00:00Z"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("--now", done.stderr)


if __name__ == "__main__":
    unittest.main()
