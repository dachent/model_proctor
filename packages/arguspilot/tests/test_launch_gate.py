"""P01: the launcher's first gate answers RUN-1 before anything starts.

Every case drives the shipped CLI or the module's public entry point; the
readings are a fixture file, never this machine, so the suite is hermetic.
"""
import json
import os
import subprocess
import sys
import tempfile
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
from pathlib import Path

from _resolved import same_path
from _support import PKG, REPO_ROOT, import_package

import_package()
import launch_gate  # noqa: E402  (it puts core/ on sys.path)
import hooks_check  # noqa: E402
import preflight_channel  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "launch"
LOCK = json.loads((FIXTURES / "versions.lock.json").read_text(encoding="utf-8"))
OK = json.loads((FIXTURES / "observed.ok.json").read_text(encoding="utf-8"))
MISMATCH = json.loads(
    (FIXTURES / "observed.mismatch.json").read_text(encoding="utf-8"))


def proven(tmp):
    """A repository whose shipped hook has a passing record.

    22c/22e: a launch needs a proven hook, so a test about the config's surfaces
    or credentials names this tree; its hook is the harness's own file and its
    record is made by hooks_check.record under BVH_PATH_STATE.
    """
    import shutil
    import hooks_check
    tree = Path(tmp) / "proven"
    if (tree / ".githooks" / "pre-push").is_file():
        os.environ["BVH_PATH_STATE"] = str(Path(tmp) / "state")
        return tree
    tree.mkdir()
    state = Path(tmp) / "state"
    state.mkdir(exist_ok=True)
    os.environ["BVH_PATH_STATE"] = str(state)

    def git(*argv):
        done = subprocess.run(["git", *argv], cwd=str(tree),
                              capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr
    git("init", "-q")
    (tree / ".githooks").mkdir()
    shutil.copy2(REPO_ROOT / ".githooks" / "pre-push",
                 tree / ".githooks" / "pre-push")
    (tree / "README.md").write_text("a fixture" + chr(10), encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "commit", "-qm", "the base")
    git("config", "core.hooksPath", ".githooks")
    git("config", "bvh.harness", str(REPO_ROOT))
    body = hooks_check.record(str(tree))
    assert body.get("code") is None, body
    return tree


def readings_from_lock(lock):
    """Readings that match a lock exactly — the positive control's input."""
    out = {}
    for name, entry in lock["components"].items():
        out[name] = {"version": entry["version"], "sha256": entry.get("sha256")}
    return out


def write_config(folder, data, lock=None):
    """One launch.json in `folder`, with a lock copied beside it.

    `lock` is a document or a path to one (the planted machine's own file).
    """
    folder = Path(folder)
    target = folder / "versions.lock.json"
    document = LOCK if lock is None else lock
    if isinstance(document, (str, Path)):
        target.write_bytes(Path(document).read_bytes())
    else:
        target.write_text(json.dumps(document), encoding="utf-8")
    document = {"schema": launch_gate.SCHEMA, "lock": "versions.lock.json",
                "credentials": {}, "surfaces": {}}
    document.update(data)
    path = folder / "launch.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def planted(folder, **over):
    """A machine the shipped command measures, and a lock that names it (r49)."""
    root = Path(folder) / "machine"
    env = preflight_channel.plant(root, **over)
    lock = preflight_channel.lock(root / "versions.lock.json", env)
    return env, lock, root


def cli(*args, env=None, cwd=None):
    """The shipped CLI, with a controlled environment and a scratch cwd."""
    with tempfile.TemporaryDirectory(prefix="launch-cli-") as scratch:
        environment = dict(os.environ if env is None else env,
                           TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                           PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, str(PKG / "launch_gate.py"), *args],
            cwd=str(cwd or scratch), env=environment, capture_output=True,
            text=True, timeout=120)


def with_proven(what):
    """A proven repository for a CLI call: handed to it as the tree."""
    with tempfile.TemporaryDirectory(prefix="launch-proven-") as scratch:
        return what(proven(scratch))


class Surfaces(unittest.TestCase):
    # 5 #57 / RQ1-46: an enabled surface with no producer stops the launch.
    # No docstring: core/seed_runner.py reads the verdict from the "... ok" after
    # the method name, and unittest prints a docstring in its place.
    def test_an_enabled_surface_without_a_producer_refuses(self):
        with tempfile.TemporaryDirectory(prefix="launch-surface-") as tmp:
            config = write_config(
                tmp, {"surfaces": {"runner": {"enabled": True,
                                              "producer": "producer.py"}}})
            looked_for = str(Path(tmp).resolve() / "producer.py")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK, repo=str(proven(tmp)))
            self.assertEqual(caught.exception.code, "surface_without_producer")
            text = " ".join(caught.exception.problems)
            self.assertIn("runner", text, "the surface is not named")
            self.assertIn(looked_for, text, "the path it looked for is not named")
            self.assertTrue(same_path(looked_for, Path(tmp) / "producer.py"))

            # The clean twin: the same surface with its producer on disk passes.
            (Path(tmp) / "producer.py").write_text("# producer\n",
                                                   encoding="utf-8")
            report = launch_gate.require_launch(config, observed=OK, repo=str(proven(tmp)))
            self.assertTrue(report["ok"])
            self.assertTrue(report["surfaces"]["runner"]["exists"])

            # A disabled surface needs no producer.
            config = write_config(
                tmp, {"surfaces": {"runner": {"enabled": False}}})
            self.assertTrue(launch_gate.require_launch(
                config, observed=OK, repo=str(proven(tmp)))["ok"])


class Credential(unittest.TestCase):
    def test_a_missing_credential_fails_before_launch(self):
        """5 #43: a named credential that is not set refuses, and names only itself."""
        with tempfile.TemporaryDirectory(prefix="launch-cred-") as tmp:
            config = write_config(
                tmp, {"credentials": {"agent_key": "BVH_TEST_AGENT_KEY"}})
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK, environ={},
                                           repo=str(proven(tmp)))
            self.assertEqual(caught.exception.code, "credential_missing")
            text = " ".join(caught.exception.problems)
            self.assertIn("agent_key", text)
            self.assertIn("BVH_TEST_AGENT_KEY", text)

            # The clean twin: the variable set (to any non-blank value) passes,
            # and the value never reaches the report.
            report = launch_gate.require_launch(
                config, observed=OK, repo=str(proven(tmp)),
                environ={"BVH_TEST_AGENT_KEY": "value-1234-not-a-real-key"})
            self.assertTrue(report["ok"])
            self.assertNotIn("value-1234", json.dumps(report))

            # An empty variable is not a credential either.
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK, repo=str(proven(tmp)),
                                           environ={"BVH_TEST_AGENT_KEY": "  "})
            self.assertEqual(caught.exception.code, "credential_missing")

            # The shipped CLI agrees: exit 4, the code in the JSON report.
            env, lock, root = planted(tmp)
            config = write_config(tmp, {"credentials": {
                "agent_key": "BVH_TEST_AGENT_KEY"}}, lock=lock)
            environ = preflight_channel.environ(env)
            environ.pop("BVH_TEST_AGENT_KEY", None)
            done = cli("--config", str(config), "--json",
                       env=environ, cwd=root)
            self.assertEqual(done.returncode, launch_gate.EXIT_REFUSED,
                             done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["code"], "credential_missing")


class Refusal(unittest.TestCase):
    # The lock names Superpowers; a machine without it refuses every launch.
    # No docstring: see Surfaces above.
    def test_a_missing_component_is_named_and_the_exit_is_documented(self):
        with tempfile.TemporaryDirectory(prefix="launch-lock-") as tmp:
            env, lock, root = planted(tmp)
            config = write_config(tmp, {"lock": str(lock)})
            body = json.loads(Path(lock).read_text(encoding="utf-8"))
            body["components"]["superpowers"]["version"] = "99.0.0"
            body["components"]["gitleaks"]["version"] = "99.99.99"
            Path(lock).write_text(json.dumps(body), encoding="utf-8")
            done = cli("--config", str(config), "--json",
                       env=preflight_channel.environ(env), cwd=root)
            self.assertEqual(done.returncode, launch_gate.EXIT_REFUSED,
                             done.stdout + done.stderr)
            report = json.loads(done.stdout)
            self.assertEqual(report["code"], "preflight_refused")
            problems = " ".join(report["problems"])
            self.assertIn("superpowers", problems, "the missing component is not named")
            self.assertIn("gitleaks", problems, "a second mismatch is dropped")
            self.assertFalse(report["ok"])

            # A lock that cannot be read refuses too — never a pass.
            config = write_config(tmp, {"lock": "absent.lock"})
            done = cli("--config", str(config), "--json",
                       env=preflight_channel.environ(env), cwd=root)
            self.assertEqual(done.returncode, launch_gate.EXIT_REFUSED,
                             done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["code"], "preflight_refused")

            # The clean twin: a machine the command measures matches, exit 0 —
            # in a repository whose shipped hook has a proven record (22c/22e).
            env, lock, root = planted(tmp)      # the lock the twin case mutated
            config = write_config(tmp, {"lock": str(lock)})
            done = with_proven(lambda tree: cli(
                "--config", str(config), "--repo", str(tree), "--json",
                env=preflight_channel.environ(env), cwd=root))
            self.assertEqual(done.returncode, launch_gate.EXIT_OK,
                             done.stdout + done.stderr)


class Config(unittest.TestCase):
    def test_an_empty_unreadable_or_odd_config_refuses(self):
        """A config that cannot be read is a refusal, never an empty surface set."""
        with tempfile.TemporaryDirectory(prefix="launch-config-") as tmp:
            folder = Path(tmp)
            (folder / "versions.lock.json").write_text(json.dumps(LOCK),
                                                       encoding="utf-8")
            empty = folder / "empty.json"
            empty.write_text("", encoding="utf-8")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.load_config(empty)
            self.assertEqual(caught.exception.code, "launch_config_refused")

            duplicate = folder / "duplicate.json"
            duplicate.write_text('{"schema": "bvh.launch/1", '
                                 '"schema": "bvh.launch/1"}', encoding="utf-8")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.load_config(duplicate)
            self.assertEqual(caught.exception.code, "launch_config_refused")

            secret = folder / "secret.json"
            secret.write_text(json.dumps({
                "schema": launch_gate.SCHEMA,
                "credentials": {"agent_key": "literal-key-material-9f3a"}}),
                encoding="utf-8")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.load_config(secret)
            self.assertEqual(caught.exception.code, "launch_config_refused")
            self.assertNotIn("literal-key-material", str(caught.exception))

            unknown = folder / "unknown.json"
            unknown.write_text(json.dumps({"schema": launch_gate.SCHEMA,
                                           "surface": {}}), encoding="utf-8")
            with self.assertRaises(launch_gate.LaunchRefused):
                launch_gate.load_config(unknown)

    def test_every_wrong_shape_is_one_named_refusal(self):
        """A list for the document, a null for a surface, a number for a name."""
        with tempfile.TemporaryDirectory(prefix="launch-shapes-") as tmp:
            folder = Path(tmp)
            shapes = {
                "list.json": '["bvh.launch/1"]',
                "null.json": '{"schema": "bvh.launch/1", "surfaces": null}',
                "number.json": '{"schema": "bvh.launch/1", "lock": 7}',
                "surface-null.json": ('{"schema": "bvh.launch/1", '
                                      '"surfaces": {"runner": null}}'),
                "enabled-text.json": ('{"schema": "bvh.launch/1", "surfaces": '
                                      '{"runner": {"enabled": "yes"}}}'),
                "credential-list.json": ('{"schema": "bvh.launch/1", '
                                         '"credentials": ["a"]}'),
            }
            for name, text in shapes.items():
                path = folder / name
                path.write_text(text, encoding="utf-8")
                with self.subTest(shape=name):
                    with self.assertRaises(launch_gate.LaunchRefused) as caught:
                        launch_gate.load_config(path)
                    self.assertEqual(caught.exception.code,
                                     "launch_config_refused")
                    self.assertTrue(caught.exception.problems or
                                    caught.exception.detail)
            # One bad item does not hide the others: three faults, three problems.
            many = folder / "many.json"
            many.write_text(json.dumps({
                "schema": "wrong/1", "lock": 7, "extra": True,
                "surfaces": {"runner": {"enabled": "yes"}}}), encoding="utf-8")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.load_config(many)
            self.assertGreaterEqual(len(caught.exception.problems), 4,
                                    caught.exception.problems)
            self.assertNotIn("Traceback", str(caught.exception))


class Hooks(unittest.TestCase):
    """CTL-4 at a start: the tree the run happens in, checked before anything.

    The check of the hook's *presence* is not the rule: the launch also reads the
    probe record — the hooks and the gate, hashed, and a probe that showed the
    hook refusing — and a hook nobody has shown refusing does not start a run.
    """

    #: The rule in shell, over every commit a push brings (the module's own
    #: fixture text); the shipped hook calls the verb instead.
    # 22c: the hook a record counts for is the harness's own shipped one
    HONEST = (REPO_ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8")
    PERMISSIVE = "#!/bin/sh\n# a hook that is there and lets everything pass\nexit 0\n"

    def repo(self, folder, hooks_path=None, hook=None, text=None):
        """A real repository with one commit in `folder`; git answers really.

        `bvh.harness` names this repository: the shared hook text resolves its
        verb there, as a target project's would.
        """
        import subprocess as sp
        sp.run(["git", "init", "-q", str(folder)], check=True,
               capture_output=True, timeout=120)
        sp.run(["git", "config", "bvh.harness", str(REPO_ROOT)],
               cwd=str(folder), check=True, capture_output=True, timeout=120)
        (Path(folder) / "README.md").write_text("a fixture\n", encoding="utf-8")
        sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "add", "README.md"], cwd=str(folder), check=True,
               capture_output=True, timeout=120)
        sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-qm", "the base"], cwd=str(folder), check=True,
               capture_output=True, timeout=120)
        if hooks_path is not None:
            sp.run(["git", "config", "core.hooksPath", hooks_path],
                   cwd=str(folder), check=True, capture_output=True, timeout=120)
        if hook is not None:
            target = Path(folder) / hooks_path / "pre-push"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text or self.PERMISSIVE, encoding="utf-8",
                              newline="")
        return folder

    def test_an_unset_hooks_path_refuses_the_launch(self):
        with tempfile.TemporaryDirectory(prefix="launch-hooks-") as tmp:
            config = write_config(tmp, {})
            tree = self.repo(Path(tmp) / "tree")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK, repo=str(tree))
            self.assertEqual(caught.exception.code, "hooks_refused")
            self.assertIn("hooks_path_unset", " ".join(caught.exception.problems))

            # the clean twin: a hooks path, a pre-push hook on disk and the
            # probe record made on exactly it — the launch goes on
            import hooks_check
            state = Path(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            tree = self.repo(Path(tmp) / "twin", hooks_path=".git/hooks",
                             hook=".git/hooks", text=self.HONEST)
            body = hooks_check.record(str(tree))
            self.assertIsNone(body["code"], body)
            report = launch_gate.require_launch(config, observed=OK,
                                                repo=str(tree))
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["hooks"]["ok"], report["hooks"])
            self.assertTrue(same_path(report["hooks"]["repo"], Path(tree)))
            self.assertEqual(report["hooks"]["probe"]["fingerprint"],
                             body["fingerprint"])

    def test_a_hook_that_lets_everything_pass_does_not_start_a_run(self):
        """41: a hook that is not the shipped one is refused by name, whatever
        it does — an inert hook and an honest foreign one alike. A project's own
        checks belong in its CI.
        """
        with tempfile.TemporaryDirectory(prefix="launch-permissive-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            config = write_config(tmp, {})
            tree = self.repo(Path(tmp) / "tree", hooks_path=".git/hooks",
                             hook=".git/hooks", text=self.PERMISSIVE)
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK, repo=str(tree))
            self.assertEqual(caught.exception.code, "hooks_refused")
            self.assertIn("hook_not_shipped", " ".join(caught.exception.problems))

    def test_a_first_launch_makes_the_record_without_a_manual_step(self):
        """The owner types nothing: a fresh project's first launch probes once."""
        with tempfile.TemporaryDirectory(prefix="launch-first-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            config = write_config(tmp, {})
            tree = self.repo(Path(tmp) / "tree", hooks_path=".git/hooks",
                             hook=".git/hooks", text=self.HONEST)
            self.assertEqual(list(state.glob("hooks-probe-*.json")), [])
            report = launch_gate.require_launch(config, observed=OK,
                                                repo=str(tree))
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["hooks"]["probe"]["made_by"], "this launch")
            self.assertEqual(len(list(state.glob("hooks-probe-*.json"))), 1)
            # the second launch reads it and probes nothing
            again = launch_gate.require_launch(config, observed=OK, repo=str(tree))
            self.assertEqual(again["hooks"]["probe"]["made_by"], "an earlier probe")
            self.assertEqual(again["hooks"]["probe"]["fingerprint"],
                             report["hooks"]["probe"]["fingerprint"])

    def test_two_launches_at_once_do_not_break_each_other(self):
        with tempfile.TemporaryDirectory(prefix="launch-race-") as tmp:
            import threading
            state = Path(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            config = write_config(tmp, {})
            tree = self.repo(Path(tmp) / "tree", hooks_path=".git/hooks",
                             hook=".git/hooks", text=self.HONEST)
            answers = []

            def launch():
                try:
                    answers.append(("ok", launch_gate.require_launch(
                        config, observed=OK, repo=str(tree))))
                except launch_gate.LaunchRefused as exc:   # noqa: BLE001
                    answers.append(("refused", exc.code))
                except BaseException as exc:               # noqa: BLE001
                    answers.append(("raised", "%s: %s"
                                    % (type(exc).__name__, exc)))

            threads = [threading.Thread(target=launch) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual([one[0] for one in answers], ["ok", "ok"], answers)
            self.assertEqual(len(list(state.glob("hooks-probe-*.json"))), 1)

    def test_a_project_without_core_is_launched_through_the_named_harness(self):
        """A target project has no core/: the launch names the installed harness.

        The record is made by the launch, and the shipped hook resolves its verb
        the same way the probe does — so the probe must pass on it.
        """
        with tempfile.TemporaryDirectory(prefix="launch-target-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            config = write_config(tmp, {})
            tree = self.repo(Path(tmp) / "target", hooks_path=".githooks")
            (Path(tree) / ".githooks").mkdir()
            (Path(tree) / ".githooks" / "pre-push").write_text(
                (REPO_ROOT / ".githooks" / "pre-push").read_text(
                    encoding="utf-8"), encoding="utf-8", newline="")
            subprocess.run(["git", "config", "bvh.harness", str(REPO_ROOT)],
                           cwd=str(tree), check=True, capture_output=True,
                           timeout=120)
            report = launch_gate.require_launch(config, observed=OK,
                                                repo=str(tree))
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["hooks"]["probe"]["made_by"], "this launch")

    def test_a_project_with_no_engine_refuses_by_name(self):
        with tempfile.TemporaryDirectory(prefix="launch-noengine-") as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            config = write_config(tmp, {})
            tree = self.repo(Path(tmp) / "target", hooks_path=".githooks")
            subprocess.run(["git", "config", "--unset", "bvh.harness"],
                           cwd=str(tree), capture_output=True, timeout=120)
            (Path(tree) / ".githooks").mkdir()
            (Path(tree) / ".githooks" / "pre-push").write_text(
                (REPO_ROOT / ".githooks" / "pre-push").read_text(
                    encoding="utf-8"), encoding="utf-8", newline="")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK, repo=str(tree))
            self.assertIn("harness_unset", " ".join(caught.exception.problems))
            self.assertIn("bvh.harness",
                          " ".join(caught.exception.problems))

    def test_a_changed_hook_makes_the_record_stale_and_refuses(self):
        with tempfile.TemporaryDirectory(prefix="launch-stale-") as tmp:
            import hooks_check
            state = Path(tmp) / "state"
            state.mkdir()
            os.environ["BVH_PATH_STATE"] = str(state)
            self.addCleanup(os.environ.pop, "BVH_PATH_STATE", None)
            config = write_config(tmp, {})
            tree = self.repo(Path(tmp) / "tree", hooks_path=".git/hooks",
                             hook=".git/hooks", text=self.HONEST)
            self.assertIsNone(hooks_check.record(str(tree))["code"])
            launch_gate.require_launch(config, observed=OK, repo=str(tree))
            (Path(tree) / ".git" / "hooks" / "pre-push").write_text(
                self.PERMISSIVE, encoding="utf-8", newline="")
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK, repo=str(tree))
            # 41: a changed hook is a hook that is not the shipped one
            self.assertIn("hook_not_shipped", " ".join(caught.exception.problems))

    def test_a_tree_that_is_not_a_repository_is_recorded(self):
        # 22e: the rule changed on purpose — a folder that is not a repository
        # has no hook to prove, so the launch refuses with that code.
        with tempfile.TemporaryDirectory(prefix="launch-norepo-") as tmp:
            config = write_config(tmp, {})
            plain = Path(tmp) / "plain"
            plain.mkdir()
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK,
                                           repo=str(plain))
            self.assertEqual(caught.exception.code, "hooks_refused")
            self.assertIn("repo_not_a_repository",
                          " ".join(caught.exception.problems))

    def test_no_repository_named_is_recorded_and_not_a_pass(self):
        # 22e: the rule changed on purpose — no repository named is a refusal
        # with its own code, never a pass with a recorded blank.
        with tempfile.TemporaryDirectory(prefix="launch-noname-") as tmp:
            config = write_config(tmp, {})
            with self.assertRaises(launch_gate.LaunchRefused) as caught:
                launch_gate.require_launch(config, observed=OK)
            self.assertEqual(caught.exception.code, "hooks_refused")
            self.assertIn("repo_not_named",
                          " ".join(caught.exception.problems))


class Shipped(unittest.TestCase):
    def test_the_shipped_config_passes_its_own_gate(self):
        """The repository's own launch.json names only producers that exist here."""
        config = launch_gate.load_config(PKG / "launch.json")
        lock = json.loads((REPO_ROOT / "versions.lock.json")
                          .read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="launch-shipped-") as tree:
            report = launch_gate.require_launch(
                config, observed=readings_from_lock(lock),
                repo=str(proven(tree)))
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["surfaces"], "the shipped config enables nothing")
        for name, surface in report["surfaces"].items():
            self.assertTrue(surface["exists"], f"{name} has no producer")

    def test_the_shipped_command_refuses_bad_readings_in_a_proven_tree(self):
        # SEL-a12 / O63, r49: the shipped entry point measures the machine it
        # runs on and refuses a lock the measured components cannot meet, with
        # every problem naming its component -- a tree whose shipped hook has a
        # passing record, so the hooks check cannot answer first. (The name is
        # the registry row's; the readings are no longer a caller's file.)
        with tempfile.TemporaryDirectory(prefix="launch-shipped-bad-") as tree:
            env, lock, root = planted(tree)
            body = json.loads(Path(lock).read_text(encoding="utf-8"))
            for name in ("superpowers", "gitleaks"):
                body["components"][name]["version"] = "99.0.0"
            Path(lock).write_text(json.dumps(body), encoding="utf-8")
            config = write_config(tree, {"lock": str(lock)})
            done = cli("--config", str(config), "--repo", str(proven(tree)),
                       "--json", env=preflight_channel.environ(env), cwd=root)
        self.assertEqual(done.returncode, launch_gate.EXIT_REFUSED,
                         done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], "preflight_refused", report)
        self.assertFalse(report["ok"], report)
        self.assertGreaterEqual(len(report["problems"]), 1,
                                "a refusal that names nothing")
        for problem in report["problems"]:
            self.assertRegex(problem,
                             r"^(kimi_code|superpowers|gitleaks|python)",
                             "a problem does not name its component")

    def test_the_shipped_command_refuses_a_tree_without_a_hook_by_name(self):
        # The other case, r49: a machine the command measures and matches, and a
        # repository with no core.hooksPath. The refusal is the hook's own, by
        # its own code -- never a silent pass and never the preflight's code.
        with tempfile.TemporaryDirectory(prefix="launch-nohook-") as scratch:
            folder = Path(scratch)
            env, lock, root = planted(folder)
            config = write_config(folder, {"lock": str(lock)})
            plain = folder / "plain"
            plain.mkdir()

            def git(*argv):
                done = subprocess.run(["git", *argv], cwd=str(plain),
                                      capture_output=True, text=True,
                                      timeout=120)
                self.assertEqual(done.returncode, 0, done.stderr)
            git("init", "-q")
            (plain / "README.md").write_text("a fixture" + chr(10),
                                             encoding="utf-8")
            git("add", "-A")
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-qm", "the base")
            self.assertEqual(subprocess.run(
                ["git", "config", "--get", "core.hooksPath"], cwd=str(plain),
                capture_output=True, text=True, timeout=120).returncode, 1,
                "the fixture tree has a hooks path")
            done = cli("--config", str(config), "--repo", str(plain),
                       "--json", env=preflight_channel.environ(env), cwd=root)
            # the same reading the gate takes, in this process: one source
            hook_code = hooks_check.check(str(plain)).code
        self.assertTrue(hook_code, "the fixture tree has a hook the check passes")
        self.assertEqual(done.returncode, launch_gate.EXIT_REFUSED,
                         done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], "hooks_refused", report)
        self.assertFalse(report["ok"], report)
        self.assertTrue(any(problem.startswith("%s:" % (hook_code,))
                            for problem in report["problems"]),
                        "the refusal does not name the hook's own code (%s): %s"
                        % (hook_code, report["problems"]))

    def test_the_gate_on_this_machine_is_a_report_not_a_crash(self):
        """The entry point as it ships: real readings, relative config, no stand-in."""
        import os
        with tempfile.TemporaryDirectory(prefix="launch-prod-") as scratch:
            env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                       PYTHONIOENCODING="utf-8")
            done = subprocess.run([sys.executable, str(PKG / "launch_gate.py"),
                                   "--config", "launch.json", "--json"],
                                  cwd=str(PKG), env=env, capture_output=True,
                                  text=True, timeout=180)
            self.assertIn(done.returncode, (launch_gate.EXIT_OK,
                                            launch_gate.EXIT_REFUSED),
                          done.stdout + done.stderr)
            self.assertNotIn("Traceback", done.stdout + done.stderr)
            report = json.loads(done.stdout)
            self.assertEqual(report["ok"], done.returncode == launch_gate.EXIT_OK)
            self.assertTrue(report["lock"].endswith("versions.lock.json"))
            if done.returncode == launch_gate.EXIT_REFUSED:
                # 22e: the folder the command stands in is named; a refusal
                # always names something. Which refusal it is, and that each
                # problem names its component, is shown by the two nodes above
                # (a proven tree and a tree without a hook); this one stands on
                # whatever this machine reads, so it only requires a report.
                self.assertIn(report["code"], ("preflight_refused",
                                                "hooks_refused"))
                self.assertTrue(report["problems"],
                                "a refusal that names nothing")
            else:
                self.assertTrue(report["components"])


if __name__ == "__main__":
    unittest.main()
