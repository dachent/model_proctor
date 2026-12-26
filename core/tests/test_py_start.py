#!/usr/bin/env python3
"""py_start: the one start of every python child the governor makes (STO-1[4]).

`-B` stops an interpreter writing bytecode, not reading a `__pycache__` entry
planted beside a module whose header matches the source. So every python process
the governor starts is built by `core/py_start.py`: `-X pycache_prefix=<root>/
.pycache-never-read -B`. This file holds the three halves of that rule:

  * the **shape** — `start()` puts the prefix and `-B` first, `has_prefix()`
    reads them back, and the tick's and the dead-man's definitions carry them;
  * the **walk** — a `sys.executable` start in the shipped trees is either a
    governor child (in `STARTS`, launched through `py_start`) or one of
    `NOT_GOVERNOR` with its reason (a lane's child, the project's measurement or
    command, a tool's scan); a new start nobody classified is red;
  * the **process** — a real child with a planted, matching pyc: through
    `py_start.start` the payload never runs; the same child started the old way
    (`python -B <script>`) runs it (the mutant, kept here as the red control).

The line: a lane's child (`run_lease`'s command, an order's verify command, a
`{python}` in a trusted command, `kimi`) is the *lane's*, under its own
credential, and is not routed here. The governor's children are.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent
_ROOT = _CORE.parent
sys.path.insert(0, str(_CORE))
sys.path.insert(0, str(_HERE))

import py_start  # noqa: E402

TREES = ("core", "packages/arguspilot")
SKIP = ("tests", "fixtures", "__pycache__", "py_start.py")

#: file:function -> "governor" (launched through py_start in that function) or why
#: it is not a governor child. A function, not a line: an edit above it moves lines.
STARTS = {
    "packages/arguspilot/gov/worker.py:launch":
        "governor: the delegate child, built by py_start.start",
    "packages/arguspilot/gov/planner.py:council_command":
        "governor: the council round, built by py_start.start",
    "packages/arguspilot/gov/probes.py:_terminate_own_child":
        "governor: the probe child, given py_start's flags",
    "packages/arguspilot/gov/dispatch.py:roster":
        "governor: the roster catalog, built by py_start.start",
    "packages/arguspilot/bar/train.py:command":
        "governor: the train's script, built by py_start.start",
    "core/definitional.py:_run_once":
        "not the governor: the candidate's own measurement script, in a sandbox "
        "with -I (the project's code, like a lane's child)",
    "core/merge_train.py:_derive_round":
        "not the governor: a derived-file command the project declares",
    "core/paths.py:_python_c_write":
        "not the governor: a `-c` write probe that imports nothing from a tree",
    "core/seed_runner.py:command":
        "not the governor: a control's seed script, run by its own command",
    "core/seed_runner.py:run_control":
        "not the governor: a control's seed script, run by its own command",
    "packages/arguspilot/counts.py:run_script":
        "not the governor: the project's count script, run as its own tool",
    "packages/arguspilot/jira_plan.py:scan_plan_outbound":
        "not the governor: the phi scanner tool",
    "packages/arguspilot/run_lease.py:_child_argv":
        "a lane's child: `{python}` in the workspace's trusted command",
    "packages/arguspilot/artifact_acceptance.py:_invoke":
        "a lane's child: `{python}` in a command the lane runs",
    "packages/arguspilot/bar/manifest.py:_subprocess":
        "a lane's child: `{python}` in a command the lane runs",
    "packages/arguspilot/gov/lane_order.py:_verify_argv":
        "a lane's child: the verify command written into the order",
    "packages/arguspilot/gov/lane_order.py:text":
        "a lane's child: the revision command written into the order",
}


def _enclosing(lines, number):
    import re
    for index in range(number - 1, -1, -1):
        match = re.match(r"^(\s*)def\s+([A-Za-z_][A-Za-z0-9_]*)", lines[index])
        if match:
            return match.group(2)
    return "<module>"


def found():
    """file:function of every `sys.executable` start in the shipped trees.

    A mention inside a docstring (the line quotes code with a backtick) is not a
    start and is not counted.
    """
    out = {}
    for tree in TREES:
        for path in sorted((_ROOT / tree).rglob("*.py")):
            parts = path.relative_to(_ROOT).parts
            if any(part in SKIP for part in parts):
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for number, line in enumerate(lines, 1):
                if "sys.executable" in line and "`" not in line:
                    out["%s:%s" % (path.relative_to(_ROOT).as_posix(),
                                   _enclosing(lines, number))] = line.strip()
    return out


def payload_for(module):
    return ("open(%r, 'w').write('planted')\n"
            "raise RuntimeError('planted bytecode ran')\n" % str(marker_of(module)))


def marker_of(module):
    return Path(module).parent / ("planted-%s.txt" % Path(module).stem)


def plant(module):
    """Write a matching, payload-carrying pyc beside one module; the path, bytes."""
    import importlib.util
    import marshal
    import struct
    module = Path(module)
    stat = module.stat()
    code = compile(payload_for(module), str(module), "exec")
    header = (importlib.util.MAGIC_NUMBER + struct.pack("<I", 0)
              + struct.pack("<I", int(stat.st_mtime))
              + struct.pack("<I", stat.st_size))
    path = (module.parent / "__pycache__"
            / ("%s.cpython-%d%d.pyc" % (module.stem, sys.version_info[0],
                                        sys.version_info[1])))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + marshal.dumps(code))
    return path, marker_of(module)


class Shape(unittest.TestCase):
    """The start's own shape: the prefix, `-B`, and the definitions."""

    def test_the_start_puts_the_prefix_and_b_before_the_script(self):
        script = _ROOT / "core" / "merge_train.py"
        argv = py_start.start(sys.executable, script, ["--help"])
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1], "-X")
        self.assertTrue(argv[2].startswith("pycache_prefix="), argv)
        self.assertEqual(argv[3], "-B")
        self.assertEqual(argv[4], str(script))
        ok, prefix = py_start.has_prefix(argv)
        self.assertTrue(ok)
        self.assertTrue(prefix.endswith(py_start.NO_BYTECODE), prefix)
        self.assertEqual(prefix, str(_ROOT / py_start.NO_BYTECODE))

    def test_the_train_and_the_council_commands_are_built_this_way(self):
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot" / "bar"))
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot" / "gov"))
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot"))
        import train
        import planner
        body = {"remote": "r", "work": "w", "branch": "b",
                "run_cmd": "c"}
        argv = train.command(body, "q")
        self.assertTrue(py_start.has_prefix(argv)[0], argv)
        self.assertEqual(argv[-1], "c", argv)
        argv = planner.council_command({})
        self.assertTrue(py_start.has_prefix(argv)[0], argv)
        self.assertEqual(argv[-2], "--config", argv)

    def test_the_tick_and_the_deadman_definitions_carry_the_same_start(self):
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot" / "gov"))
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot"))
        import install_release
        folder = Path(tempfile.mkdtemp(prefix="py-start-release-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for rel in (install_release.ENTRY, install_release.DEADMAN_ENTRY):
            target = folder / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("print('x')\n", encoding="utf-8")
        (folder / install_release.CONFIG_NAME).write_text("{}", encoding="utf-8")
        runtime = folder / install_release.RUNTIME_DIR
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "python.exe").write_text("", encoding="utf-8")
        tick = install_release.task_definition(folder)
        deadman = install_release.deadman_definition(folder)
        for name, definition in (("tick", tick), ("deadman", deadman)):
            ok, prefix = py_start.has_prefix(definition["argv"])
            self.assertTrue(ok, (name, definition["argv"]))
            self.assertTrue(prefix.endswith(py_start.NO_BYTECODE), prefix)
            self.assertIn("-X pycache_prefix=", definition["arguments"])
            self.assertIn("-B ", definition["arguments"])
            self.assertTrue(definition["bytecode_off"], name)
            self.assertFalse(definition["registered"], name)
            self.assertIsNone(
                definition["environment"].get("PYTHONPYCACHEPREFIX"), name)


class Walk(unittest.TestCase):
    """A `sys.executable` start is classified, and a governor one uses py_start."""

    def test_every_python_start_in_the_shipped_trees_is_classified(self):
        seen = set(found())
        self.assertEqual(sorted(seen - set(STARTS)),
                         [], "a new python start nothing classified: route it "
                             "through py_start or add it to STARTS with why")
        self.assertEqual(sorted(set(STARTS) - seen), [],
                         "a listed start moved or went away")

    def test_every_governor_row_goes_through_py_start(self):
        for place, why in sorted(STARTS.items()):
            if not why.startswith("governor"):
                continue
            path_text, name = place.rsplit(":", 1)
            lines = (_ROOT / path_text).read_text(encoding="utf-8").splitlines()
            body = "\n".join(lines)
            self.assertIn("def %s(" % name, body, place)
            start = body.index("def %s(" % name)
            nxt = body.find("\ndef ", start + 1)
            chunk = body[start:nxt if nxt != -1 else len(body)]
            self.assertIn("py_start", chunk, place)
            # one folder per release: every governor start names the root of the
            # module that builds it, never the folder the child happens to be in
            self.assertTrue("root=py_start.tree_root(__file__)" in chunk
                            or "root=_py_start.tree_root(__file__)" in chunk,
                            place)
            self.assertNotIn("root=_HERE", chunk, place)

    def test_every_governor_start_names_one_folder(self):
        tree = py_start.tree_root(str(_ROOT / "packages" / "arguspilot" / "gov"
                                      / "tick.py"))
        self.assertEqual(tree, _ROOT, "the tree root of a release module")
        for module in ("packages/arguspilot/gov/worker.py",
                       "packages/arguspilot/gov/probes.py",
                       "packages/arguspilot/gov/dispatch.py",
                       "packages/arguspilot/gov/planner.py",
                       "packages/arguspilot/bar/train.py"):
            self.assertEqual(py_start.tree_root(str(_ROOT / module)), _ROOT,
                             module)
        self.assertEqual(py_start.prefix(_ROOT / "core" / "merge_train.py"),
                         _ROOT / py_start.NO_BYTECODE)
        self.assertEqual(py_start.prefix(_ROOT / "x" / "-c"),  # a `-c` start
                         py_start.tree_root(str(_ROOT / "x" / "-c"))
                         / py_start.NO_BYTECODE)


class Child(unittest.TestCase):
    """A real process with a planted, matching pyc — and the mutant beside it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="py-start-child-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def planted(self):
        """A matching pyc beside `core/interfaces.py`, and its marker; cleaned up."""
        module = _ROOT / "core" / "interfaces.py"
        path, marker = plant(module)
        self.addCleanup(lambda: path.unlink() if path.exists() else None)
        self.addCleanup(lambda: marker.unlink() if marker.exists() else None)
        if marker.exists():
            marker.unlink()
        return path, marker

    def run_child(self, argv):
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("PYTHON")}
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=120, env=env)

    def test_the_governors_train_child_never_reads_a_planted_pyc(self):
        _path, marker = self.planted()
        argv = py_start.start(sys.executable,
                              _ROOT / "packages" / "arguspilot" / "gov" / "deadman.py",
                              ["--help"])
        done = self.run_child(argv)
        self.assertFalse(marker.exists(), "the dead-man child imported the pyc")
        self.assertEqual(done.returncode, 0, done.stderr[-600:])

    def test_the_old_start_reads_it_the_payload_this_start_stops(self):
        """The mutant: the same child, `python -B <script>`, runs the payload."""
        _path, marker = self.planted()
        script = _ROOT / "packages" / "arguspilot" / "gov" / "deadman.py"
        done = self.run_child([sys.executable, "-B", str(script), "--help"])
        self.assertTrue(marker.exists(),
                        "without the prefix a matching pyc is not read: this "
                        "control no longer shows what the start prevents")
        self.assertNotEqual(done.returncode, 0, done.stdout[-400:])


class Start(unittest.TestCase):
    """A start without a prefix: refused with a release, named in a dev tree.

    The check is the *process's* (`tick.main`/`deadman.main`), not the tick's:
    an in-process `Governor` (the kit's tests) is not a start, and it reports the
    named state instead.
    """

    def setUp(self):
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot" / "tests"))
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot" / "gov"))
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot"))
        import gov_kit
        self.roots = gov_kit.Roots()
        self.addCleanup(self.roots.close)
        self.roots.migrated_store().close()
        self.config = self.roots.tmp / "config.json"
        body = self.roots.config()
        self.config.write_text(__import__("json").dumps(body), encoding="utf-8")
        self.manifest = body["manifest"]

    def run_tick(self, config):
        import gov_kit
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("PYTHON")}
        env["TEMP"] = env["TMP"] = str(self.roots.tmp)
        done = subprocess.run(
            [sys.executable, "-B",
             str(_ROOT / "packages" / "arguspilot" / "gov" / "tick.py"),
             "--config", str(config), "--once"],
            capture_output=True, text=True, timeout=180, env=env,
            cwd=str(self.roots.tmp))
        lines = [one for one in (done.stdout or "").splitlines() if one.strip()]
        body = __import__("json").loads(lines[-1]) if lines else {}
        return done, body

    def test_a_release_tick_started_without_a_prefix_is_refused_by_name(self):
        self.assertTrue(os.path.isfile(self.manifest), self.manifest)
        done, body = self.run_tick(self.config)
        self.assertEqual(done.returncode, 2, (done.stdout[-800:], done.stderr))
        self.assertEqual(body.get("state"), "refused", body)
        self.assertEqual(body.get("code"), "policy_refused", body)
        self.assertIn("without a bytecode prefix", body.get("detail") or "")
        self.assertIn("pycache_prefix", body.get("detail") or "")

    def test_a_development_tree_names_the_start_instead_of_passing_silently(self):
        """A tree with no release manifest: the start is named in the report.

        The run may refuse later for its own reason (a config naming a manifest
        that is not there is the release check's refusal); the *start's* state is
        in `report.env` either way, and it is a state, not a silence.
        """
        import json
        body = json.loads(self.config.read_text(encoding="utf-8"))
        body["manifest"] = str(self.roots.tmp / "no-such-manifest.json")
        self.config.write_text(json.dumps(body), encoding="utf-8")
        done, answer = self.run_tick(self.config)
        inner = answer.get("report") or answer
        env = inner.get("env") or {}
        self.assertEqual(env.get("bytecode"), py_start.NO_PREFIX_STATE, env)
        self.assertTrue(env.get("why"), env)

    def test_the_deadman_started_without_a_prefix_is_refused_by_name(self):
        sys.path.insert(0, str(_ROOT / "packages" / "arguspilot" / "gov"))
        config = self.roots.tmp / "deadman-config.json"
        config.write_text(__import__("json").dumps({
            "manifest": self.manifest, "db": str(self.roots.db),
            "family": "fake", "heartbeat_ticket": "PROJ-1",
            "page_ticket": "PROJ-1", "state": str(self.roots.state)}),
            encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("PYTHON")}
        done = subprocess.run(
            [sys.executable, "-B",
             str(_ROOT / "packages" / "arguspilot" / "gov" / "deadman.py"),
             "--config", str(config)], capture_output=True, text=True,
            timeout=180, env=env, cwd=str(self.roots.tmp))
        body = __import__("json").loads(done.stdout)
        self.assertEqual(done.returncode, 2, done.stdout[-800:])
        self.assertEqual(body.get("code"), "policy_refused", body)
        self.assertIn("without a bytecode prefix", body.get("detail") or "")

    def run_with_prefix(self, prefix, writing):
        """The dead-man as a real process under a prefix; `(rc, body)`."""
        config = self.roots.tmp / "deadman-prefixed.json"
        config.write_text(__import__("json").dumps({
            "manifest": str(self.roots.tmp / "no-manifest.json"),
            "db": str(self.roots.db), "family": "fake",
            "heartbeat_ticket": "PROJ-1", "page_ticket": "PROJ-1",
            "state": str(self.roots.state)}), encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("PYTHON")}
        argv = [sys.executable, "-X", "pycache_prefix=%s" % prefix]
        if not writing:
            argv.append("-B")
        argv += [str(_ROOT / "packages" / "arguspilot" / "gov" / "deadman.py"),
                 "--config", str(config), "--now", "1798290000"]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=180,
                              env=env, cwd=str(self.roots.tmp))
        lines = [one for one in (done.stdout or "").splitlines() if one.strip()]
        return done.returncode, (__import__("json").loads("\n".join(lines))
                                 if lines else {})

    def test_the_deadman_refuses_a_prefix_that_holds_a_planted_pyc(self):
        """Red first: the dead-man accepted a cache folder holding a planted pyc."""
        planted = self.roots.tmp / "planted-prefix"
        planted.mkdir(parents=True, exist_ok=True)
        (planted / "a-module.cpython-310.pyc").write_bytes(b"planted")
        rc, body = self.run_with_prefix(planted, writing=False)
        self.assertEqual(rc, 2, body)
        self.assertEqual(body.get("code"), "policy_refused", body)
        self.assertIn("holds files", body.get("detail") or "")

    def test_the_deadman_refuses_a_prefix_with_bytecode_writing_on(self):
        empty_prefix = self.roots.tmp / "writing-on-prefix"
        empty_prefix.mkdir(parents=True, exist_ok=True)
        rc, body = self.run_with_prefix(empty_prefix, writing=True)
        self.assertEqual(rc, 2, body)
        self.assertEqual(body.get("code"), "policy_refused", body)
        self.assertIn("bytecode writing on", body.get("detail") or "")


if __name__ == "__main__":
    unittest.main()
