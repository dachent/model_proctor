#!/usr/bin/env python3
"""WIRE-C: the installed form — the shipped installer writes it, then it ticks.

Nothing here is injected beyond what an owner writes: the installer is given the
project's config file, the machine-local credential mapping (a name and the argv
that prints it) and the transport names; it writes the governor's config, locks
the release and authorizes it. Then the release's own config runs a first tick as
a process of its own, against the host's loopback server and the recordings the
config names.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_adapters_kimi_install.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import gov_kit  # noqa: E402

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
_CORE = _REPO / "core"
for _path in (_HERE, _PKG, str(_PKG / "gov"), _CORE, _CORE / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import jira_adapter  # noqa: E402
import selftest_gate  # noqa: E402
import kimi_fixtures as fx  # noqa: E402

LANE = "s7a/lane-a"
TICKET = "PROJ-9"
REVISION = "7d0d1585a2f9370078f077b50c4a4a48d2972f58"


class _InstalledWorld(unittest.TestCase):
    """One temp governor root, the shipped installer, and its first tick.

    The install exports a release and proves its lock, which costs most of a
    minute: one install, one proof. The world lives here, with no test method of
    its own, so a subclass's nodes never run an inherited node twice (r36: the
    ids below are distinct).
    """

    def setUp(self):
        self.saved = {name: os.environ.get(name) for name in
                      ("ARGUS_SELFTEST", "KIMI_FIXTURES_SCENE",
                       "PYTHONPYCACHEPREFIX", "USERPROFILE", "HOME",
                       "BVH_ROOT")}
        os.environ.pop("PYTHONPYCACHEPREFIX", None)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.saved_prefix = sys.pycache_prefix
        sys.pycache_prefix = None
        self.tmp = Path(tempfile.mkdtemp(prefix="wire-c-install-"))
        # the governor's roots move with BVH_ROOT: this install lives under it
        self.harness = self.tmp / "harness"
        self.root = self.harness / "gov"
        self.root.mkdir(parents=True)
        # the classes the cap reading measures live under the governor's roots
        for name in ("wt", "cache", "sessions"):
            (self.harness / name).mkdir(parents=True, exist_ok=True)
        self.project = fx.project_file(self.tmp)
        self.scene_path = self.tmp / "scene.json"
        self.scene_path.write_text(json.dumps(fx.scene(key=TICKET,
                                                       state="To Do")),
                                   encoding="utf-8")
        self.home = self.tmp / "home"
        # the session adapter's own default: ~/.kimi-code/server/instances
        self.instances = self.home / ".kimi-code" / "server" / "instances"
        self.guest = []
        self.host = None
        self.addCleanup(self._tidy)

    def _tidy(self):
        for process in reversed(self.guest):
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)
        if self.host is not None and self.host.poll() is None:
            try:
                self.host.stdin.write(json.dumps({"call": "stop"}) + "\n")
                self.host.stdin.flush()
                self.host.wait(timeout=30)
            except Exception:                  # noqa: BLE001 - it went
                self.host.kill()
                self.host.wait(timeout=30)
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        sys.pycache_prefix = self.saved_prefix
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    # -- the world ---------------------------------------------------------
    def env(self):
        env = dict(os.environ)
        env.pop("PYTHONPYCACHEPREFIX", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env[selftest_gate.ENV] = jira_adapter.selftest_token()
        env["KIMI_FIXTURES_SCENE"] = str(self.scene_path)
        # the host's own default root is the user's; this test's user is temp
        env["USERPROFILE"] = str(self.home)
        env["HOME"] = str(self.home)
        env["BVH_ROOT"] = str(self.harness)
        return env

    def start_host(self):
        self.host = subprocess.Popen(
            [sys.executable, "-X", "utf8",
             str(_HERE / "smoke" / "host_server.py"),
             "--instances", str(self.instances)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(_REPO), env=self.env())
        self.guest.append(self.host)
        line = self.host.stdout.readline()
        self.assertTrue(json.loads(line).get("ready"), line)
        # the host publishes its bearer beside the instance records; the shipped
        # reader looks for it one level up, where a real host keeps it
        published = self.instances / "server.token"
        (self.home / ".kimi-code" / "server.token").write_text(
            published.read_text(encoding="utf-8"), encoding="utf-8")

    def host_call(self, body):
        self.host.stdin.write(json.dumps(body) + "\n")
        self.host.stdin.flush()
        return json.loads(self.host.stdout.readline())

    def credentials(self, argv, tracker_argv=None):
        path = self.tmp / "credentials.json"
        profiles = {"code-host": argv,
                    "jira": tracker_argv or [sys.executable, "-c", "print()"]}
        path.write_text(json.dumps({"profile": "code-host",
                                    "profiles": profiles}), encoding="utf-8")
        return path

    def transports(self):
        # r24 (13)/r33: the tracker's transport is the shipped REST v3 one; the
        # installer refuses `tracker_transport`, and the code host keeps its own
        path = self.tmp / "transports.json"
        path.write_text(json.dumps({
            "code_transport": "kimi_fixtures:code_transport"}), encoding="utf-8")
        return path

    def tracker(self):
        """The tracker's own names, as the owner sets them for a Jira site."""
        path = self.tmp / "tracker.json"
        path.write_text(json.dumps({
            "tracker_site": "https://bvh-install-selftest.atlassian.net",
            "tracker_account": "selftest@example.invalid",
            "tracker_credential_profile": "jira"}), encoding="utf-8")
        return path

    def settings(self):
        """What an owner sets for this project: its targets and its roster."""
        path = self.tmp / "settings.json"
        path.write_text(json.dumps({
            "targets": [{"key": "t-1", "lane": LANE,
                         "repo": "example/assignment",
                         "tracker_ticket": TICKET,
                         "base_ref": "integration/s1",
                         "data_policy": {"scan": "secret-engine/v1",
                                         "fail_closed": True},
                         "selection": {"keys": [TICKET]}}],
            "roster": ["fake/one"],
            "page_ticket": TICKET,
            "installed": True,
            "seats": {"seats": {"orchestrator": {
                "model_scoped": False,
                "routes": [{"model": "fireworks/model-a",
                            "credential_env": "EXAMPLE_TOKEN"}]}}}}),
            encoding="utf-8")
        return path

    def install(self, argv, tracker_argv=None):
        """The shipped installer, as an owner runs it, into the temp root.

        The runtime copy is a stub (`--runtime`): copying this workstation's
        interpreter takes minutes, and the tick below runs the repository's own
        python over the release's config -- what is under test is the config the
        installer writes, the manifest, the lock and the authorization.
        """
        runtime = self.tmp / "runtime"
        runtime.mkdir(exist_ok=True)
        (runtime / "python.exe").write_bytes(b"MZ")
        done = subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO / "scripts" / "install.py"),
             "--governor-release", REVISION, "--gov-root", str(self.root),
             "--repo-root", str(_REPO), "--no-first-tick",
             "--runtime", str(runtime),
             "--project", str(self.project),
             "--credentials", str(self.credentials(argv, tracker_argv)),
             "--transports", str(self.transports()),
             "--tracker", str(self.tracker()),
             "--settings", str(self.settings())],
            capture_output=True, text=True, encoding="utf-8", timeout=420,
            cwd=str(_REPO), env=self.env())
        return done

    def config(self):
        # the owner's file beside the releases, not inside the locked release
        path = self.root / "config.json"
        self.assertTrue(path.is_file(), "the installer wrote no config")
        return json.loads(path.read_text(encoding="utf-8")), path

    def first_tick(self, config_path):
        """The release's own config, its own entry point, as a process."""
        done = subprocess.run(
            gov_kit.governor_start(_HERE / "kimi_fixtures.py",
                                   ["--config", config_path, "--once"]),
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            cwd=str(_REPO), env=self.env())
        for stream in (done.stdout, done.stderr):
            try:
                return done, json.loads(stream)
            except ValueError:
                continue
        self.fail("no JSON report: %r" % (done.stderr[-800:],))

    # -- the proof ---------------------------------------------------------


class Installed(_InstalledWorld):
    """The honest node: the install, the start, and the refusal by name."""

    def test_the_installed_form_starts_and_ticks(self):
        self.start_host()
        argv = [sys.executable, "-c", "print('an-invented-bearer')"]
        done = self.install(argv)
        self.assertEqual(done.returncode, 0, done.stdout[-800:] + done.stderr[-800:])
        record = json.loads(done.stdout)
        self.assertEqual(record.get("state"), "installed", record.get("state"))
        body, path = self.config()
        block = dict(body["adapters"])
        self.assertEqual(body["targets"][0]["lane"], LANE)
        self.assertEqual(block["family"], "kimi-code")
        self.assertEqual(Path(body["project"]).resolve(),
                         Path(self.project).resolve())
        self.assertEqual(block["credential_profile"], "code-host")
        self.assertEqual(block["credential_profiles"]["code-host"], argv,
                         "argv only: no value is written")
        self.assertTrue(body["project_sha256"])
        done, report = self.first_tick(path)
        # r33: the tracker is the shipped REST v3 one, so the release reaches the
        # network and is refused before any request -- the credential profile the
        # owner's mapping holds answers nothing, and the refusal names it. That is
        # the furthest honest point offline: the site rule is https://<label>
        # .atlassian.net, and no switch in the product points it at 127.0.0.1
        # (the injected seam is refused outside the selftest token).
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(report.get("state"), "refused", report)
        self.assertEqual(report.get("code"), "adapter_refused", report)
        self.assertIn("credential profile 'jira' answered nothing",
                      report.get("detail") or "", report)
        # the stand-in's scene was never touched: nothing was written
        body_scene = json.loads(self.scene_path.read_text(encoding="utf-8"))
        comments = [row for ticket in body_scene["tickets"].values()
                    for row in ticket.get("comments") or ()
                    if "bvh:page:" in row["body"]]
        self.assertEqual(comments, [])
        # and the hash the installer wrote is the rule: a changed file is refused
        import adapters
        import interfaces as ifc
        changed = json.loads(Path(body["project"]).read_text(encoding="utf-8"))
        changed["verification"]["trusted_commands"] = [["python", "-m", "json.tool"]]
        other = self.tmp / "tampered.json"
        other.write_text(json.dumps(changed), encoding="utf-8")
        try:
            adapters.build(block, config={"state": body["state"],
                                          "project": str(other),
                                          "project_sha256": body["project_sha256"]})
        except adapters.AdapterRefused as exc:
            self.assertEqual(exc.code, ifc.SCHEMA_REFUSED)
            self.assertIn("not the one accepted", exc.detail)
        else:
            self.fail("a project config the installer did not accept was built")


class InstalledTick(_InstalledWorld):
    """r35: the installer's own config runs a whole tick, in this process.

    (The honest node above stays in `Installed`; this one inherits only its
    world and helpers, so each runs once.)

    The honest node above stops at the adapter's first request (offline). This
    one takes the installed `config.json` and the installed release's code
    unchanged, builds the governor from them **in this process**, and gives the
    adapter's own seam the Jira stand-in as its transport (the seam is the
    adapter's; the installer writes no transport and this does not edit the
    config). Then one tick writes exactly one `release_changed` page, one
    comment on the stand-in with one marker, and a second tick writes none.
    """

    PAGE_TICKET = "PROJ-9"

    def test_the_installed_config_ticks_a_whole_tick(self):
        self.start_host()
        # the owner's project file names the Jira project the stand-in holds and
        # its own done word -- the fixture's default has neither (r35)
        self.project = fx.project_file(self.tmp, tracker={
            "kind": "jira", "url": "https://tracker.example.test/jira",
            "project": "PROJ",
            "statuses": {"workable": ["CODING", "In Progress"],
                         "done": ["Done"], "held": ["Waiting"]}},
            selection={"keys": [self.PAGE_TICKET]})
        token = "an-invented-token"
        done = self.install(
            [sys.executable, "-c", "print('an-invented-bearer')"],
            tracker_argv=[sys.executable, "-c", "print('%s')" % token])
        self.assertEqual(done.returncode, 0,
                         done.stdout[-800:] + done.stderr[-800:])
        body, _path = self.config()
        block = dict(body["adapters"])
        # the installer's own keys, unchanged
        self.assertEqual(block["family"], "kimi-code")
        self.assertEqual(block["tracker_site"],
                         "https://bvh-install-selftest.atlassian.net")
        self.assertEqual(block["tracker_account"], "selftest@example.invalid")
        self.assertEqual(block["tracker_credential_profile"], "jira")
        self.assertNotIn("tracker_transport", block)
        self.assertTrue(body["project_sha256"])
        # the stand-in: the page ticket and a board it can answer
        import host_instances
        import jira_double
        import tick
        # the governor runs in this process: without the test's own user folder
        # it would read the bearer and the instances of the user's real host
        own = mock.patch.dict(os.environ, self.env())
        own.start()
        self.addCleanup(own.stop)
        # (the default places are read once, when the module is first loaded)
        places = mock.patch.multiple(
            host_instances, DEFAULT_ROOT=self.instances,
            DEFAULT_TOKEN=self.home / ".kimi-code" / "server.token")
        places.start()
        self.addCleanup(places.stop)
        seen = host_instances.HostInstances()
        for place in (seen.root, seen.token_path):
            self.assertIn(self.home.resolve(), Path(place).resolve().parents,
                          "the tick would read a host outside the test's folder")
        world = jira_double.condition_world()
        world["tickets"][self.PAGE_TICKET] = {"status": "CODING"}
        double = jira_double.JiraHttpDouble(
            world, site="bvh-install-selftest.atlassian.net")
        governor = tick.Governor(body)
        try:
            # the seam the adapter itself takes: the stand-in's callable, with
            # every name (site, account, credential profile, project) from the
            # installer's config
            raw = governor._raw_tracker
            raw._transport._http = double
            self.assertEqual(type(raw).__name__, "JiraTrackerAdapter")
            # the project file's own Jira project reaches the adapter
            self.assertEqual(raw._transport.project, "PROJ",
                             "the project's own tracker.project did not reach "
                             "the adapter")
            first = governor.run_tick()
        finally:
            governor.close()
        self.assertEqual(first.adapters["tracker"], "JiraTrackerAdapter")
        paged = [one for one in first.pages
                 if one.get("code") == "release_changed"]
        self.assertEqual(len(paged), 1, first.pages)
        mine = [one for one in double._comment_rows.get(self.PAGE_TICKET) or []]
        self.assertEqual(len(mine), 1,
                         (paged, first.pages, double.calls[-6:],
                          {key: len(rows) for key, rows in
                           double._comment_rows.items()}))
        text = jira_double.text_of(mine[0]["body"])
        self.assertEqual(text.count("comment: %s" % self.PAGE_TICKET), 1,
                         "one marker, not two: %r" % (text,))
        self.assertIn("bvh:page:", text)
        # a second tick: the condition's own subject is unchanged, so no page
        governor = tick.Governor(body)
        try:
            governor._raw_tracker._transport._http = double
            second = governor.run_tick()
        finally:
            governor.close()
        # the recorded page is replayed (occurrence 0); nothing NEW is posted
        self.assertEqual([one for one in second.pages
                          if one.get("code") == "release_changed"
                          and int(one.get("occurrence") or 0) >= 1], [],
                         second.pages)
        self.assertEqual(len(double._comment_rows.get(self.PAGE_TICKET) or []), 1,
                         "the second tick posted a page")

class TrackerTransportRefused(unittest.TestCase):
    """r34: the shipped installer refuses a tracker transport, by name.

    The tracker speaks Jira Cloud REST v3 through the shipped transport (r24 13);
    a `tracker_transport` factory is not written and the install refuses. This
    holds the refusal itself: a lane that loosens it makes this node red.
    """

    def test_the_shipped_installer_refuses_a_tracker_transport(self):
        tmp = Path(tempfile.mkdtemp(prefix="wire-c-transport-"))
        self.addCleanup(__import__("shutil").rmtree, str(tmp), True)
        transports = tmp / "transports.json"
        transports.write_text(json.dumps({
            "tracker_transport": "kimi_fixtures:tracker_transport",
            "code_transport": "kimi_fixtures:code_transport"}), encoding="utf-8")
        runtime = tmp / "runtime"
        runtime.mkdir(exist_ok=True)
        (runtime / "python.exe").write_bytes(b"MZ")
        # the governor's roots move with BVH_ROOT: the release is only written
        # inside the tree the lock may name
        harness = tmp / "harness"
        root = harness / "gov"
        root.mkdir(parents=True)
        for name in ("wt", "cache", "sessions"):
            (harness / name).mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["BVH_ROOT"] = str(harness)
        env[selftest_gate.ENV] = jira_adapter.selftest_token()
        done = subprocess.run(
            [sys.executable, "-X", "utf8", str(_REPO / "scripts" / "install.py"),
             "--governor-release", REVISION, "--gov-root", str(root),
             "--repo-root", str(_REPO), "--no-first-tick",
             "--runtime", str(runtime),
             "--project", str(fx.project_file(tmp)),
             "--transports", str(transports)],
            capture_output=True, text=True, encoding="utf-8", timeout=300,
            cwd=str(_REPO), env=env)
        self.assertNotEqual(done.returncode, 0,
                            (done.stdout[-600:], done.stderr[-600:]))
        said = (done.stdout or "") + (done.stderr or "")
        self.assertIn("tracker_transport", said)
        # the refusal's OWN reason, not the generic unknown-key one: the tracker
        # speaks Jira Cloud REST v3 through the shipped transport
        self.assertIn("speaks Jira Cloud REST", said)
        # and nothing was written: no config, no release
        self.assertFalse((root / "config.json").exists(),
                         "the refused install wrote a config")


class Upgrade(unittest.TestCase):
    """Two releases over one store: the import record stands once."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wire-c-upgrade-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(str(self.tmp),
                                                           ignore_errors=True))
        self.project = fx.project_file(self.tmp)

    def write(self, root, folder, **over):
        import install_release
        return install_release.write_config(
            root, Path(root) / "releases" / folder, project=self.project,
            credentials={"profile": "code-host",
                         "profiles": {"code-host": [sys.executable, "-c",
                                                    "print('x')"]}},
            **over)

    def test_a_second_release_over_one_store_records_its_import_once(self):
        import incidents_store
        import install_release
        import state_schema
        root = self.tmp / "gov1"
        root.mkdir()
        first = self.write(root, "aaa")
        second = self.write(root, "bbb")
        # one config, the owner's file beside the releases: the second release
        # rewrites it rather than leaving a copy inside the first's locked folder
        self.assertEqual(first, second, "an upgrade keeps one config: %s"
                         % ([first, second],))
        self.assertEqual(Path(first), install_release.config_path(root))
        body = json.loads(Path(second).read_text(encoding="utf-8"))
        self.assertEqual(body["manifest"], str(root / "releases" / "bbb"
                                               / "release-manifest.json"))
        conn = state_schema.open_control(root / "state" / "control.db",
                                        create=False)
        try:
            self.assertEqual(incidents_store.source(conn), "control.db",
                             "one store, one import record")
            rows = conn.execute(
                "SELECT COUNT(*) FROM incident_imports").fetchone()
        finally:
            conn.close()
        self.assertEqual(rows[0], 1, "the record stands once")

    def test_a_json_store_at_the_derived_place_is_named_and_told_its_command(self):
        import incidents_migrate
        import state_schema
        root = self.tmp / "gov2"
        root.mkdir()
        (root / "state").mkdir()
        store = state_schema.open_control(root / "state" / "control.db",
                                         create=True)
        try:
            where = incidents_migrate.store_path(store)
        finally:
            store.close()
        Path(where).write_text("[]", encoding="utf-8")
        import install_release
        try:
            self.write(root, "ccc")
        except install_release.InstallRefused as exc:
            self.assertIn("incidents_migrate", exc.detail)
            self.assertIn("import_json", exc.detail)
        else:
            self.fail("a JSON store at the derived place was declared absent")


if __name__ == "__main__":
    unittest.main()
