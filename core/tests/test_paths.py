#!/usr/bin/env python3
"""core/paths.py: one write-path source (STO-1) and the agent-file allowlist (CTL-8).

The tests set the roots through BVH_ROOT / BVH_PATH_* environment variables, so
every write lands in a temporary directory and no real state, custody or gov
root is touched. The direct-write probes are the only writes the module makes on
its own; against a temporary root that is safe and reversible.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATHS_PY = ROOT / "core" / "paths.py"
RUNNER_PY = ROOT / "harnesses" / "kimi-code" / "runner" / "runner.py"
INSTALL_PY = ROOT / "scripts" / "install.py"

_WRITE_ROOT_KEYS = ("state", "custody", "gov", "gov_tmp", "sessions", "spool",
                    "wt", "cache", "sandbox", "scratch")


def load_paths():
    """Import the module under test by path; it has no siblings to resolve."""
    spec = importlib.util.spec_from_file_location("_paths_under_test", PATHS_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_by_path(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PathsEnv(unittest.TestCase):
    """A temporary harness root for one test; isolates every BVH_* override."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="paths-test-"))
        self.paths = load_paths()
        self._saved = {}
        overrides = {
            "BVH_ROOT": str(self.tmp / "harness"),
            "BVH_PATH_SCRATCH": str(self.tmp / "dispatch-scratch"),
            "BVH_PATH_LOOP_STATE": str(self.tmp / "loop"),
            "BVH_PATH_TOOLS": str(self.tmp / "tools"),
            "BVH_PATH_SKILLS": str(self.tmp / "skills"),
            "BVH_PATH_KIMI_HOME": str(self.tmp / "home" / ".kimi-code"),
            "BVH_PATH_CLAUDE_HOME": str(self.tmp / "home" / ".claude"),
        }
        for key, value in overrides.items():
            self._saved[key] = os.environ.get(key)
            os.environ[key] = value
        for key in ("MODEL_PROCTOR_SCRATCH", "MODEL_PROCTOR_LOOP_ROOT"):
            self._saved[key] = os.environ.get(key)
            os.environ.pop(key, None)
        self.table = self.paths.roots()

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def resolve(self, op, target, **kwargs):
        kwargs.setdefault("roots_table", self.table)
        return self.paths.resolve(op, target, **kwargs)

    def refused(self, op, target, **kwargs):
        kwargs.setdefault("roots_table", self.table)
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve(op, target, **kwargs)
        return ctx.exception


class RootsTest(PathsEnv):
    def test_roots_are_the_storage_contract_classes(self):
        roots = self.paths.roots()
        for key in _WRITE_ROOT_KEYS + ("loop_state", "tools", "skills",
                                       "kimi_home", "claude_home", "harness_root"):
            self.assertIn(key, roots)
        self.assertEqual(roots["state"], self.tmp / "harness" / "state")
        self.assertEqual(roots["scratch"], self.tmp / "dispatch-scratch")

    def test_ensure_creates_each_root(self):
        created = self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        self.assertTrue(created)
        for key in _WRITE_ROOT_KEYS:
            self.assertTrue(self.paths.roots()[key].is_dir(), key)

    def test_ensure_refuses_the_agent_for_gov_roots(self):
        with self.assertRaises(self.paths.PathRefused):
            self.paths.ensure_roots(role=self.paths.ROLE_AGENT)

    def test_non_windows_scratch_default_is_temp(self):
        self.assertEqual(self.paths._platform_scratch(True),
                         r"C:\Dev\scratch\model-proctor")
        self.assertIn("model-proctor-scratch",
                      self.paths._platform_scratch(False))


class PathResolveTest(PathsEnv):
    def test_write_inside_an_agent_root_is_allowed(self):
        target = self.paths.roots()["scratch"] / "run" / "out.txt"
        self.assertEqual(self.resolve("write", target), target)

    def test_session_root_write_allowed(self):
        target = self.paths.roots()["sessions"] / "sid" / "trace.db"
        self.assertTrue(self.resolve("write", target) == target)

    def test_out_of_root_write_is_refused(self):
        self.refused("write", self.tmp / "elsewhere" / "x.txt")

    def test_absolute_escape_refused(self):
        self.refused("write", Path(tempfile.gettempdir()) / "paths-escape.txt")

    def test_parent_traversal_refused(self):
        target = self.paths.roots()["scratch"] / ".." / ".." / "escaped.txt"
        self.refused("write", target)

    def test_state_writes_refused_for_the_agent(self):
        self.refused("write", self.paths.roots()["state"] / "control.db")

    def test_state_wal_and_shm_refused(self):
        state = self.paths.roots()["state"]
        self.refused("write", state / "control.db-wal")
        self.refused("write", state / "control.db-shm")

    def test_custody_delete_and_overwrite_refused(self):
        custody = self.paths.roots()["custody"] / "KEY" / "run"
        self.refused("write", custody / "receipt.json")
        self.refused("overwrite", custody / "receipt.json")
        self.refused("delete", custody / "receipt.json")
        self.refused("rename", custody / "receipt.json")

    def test_gov_runtime_writes_refused(self):
        gov = self.paths.roots()["gov"]
        self.refused("write", gov / "code" / "governor.py")
        self.refused("write", gov / "venv" / "Scripts" / "python.exe")
        self.refused("write", gov / "code" / "__pycache__" / "governor.cpython-310.pyc")
        self.refused("write", gov / "tmp" / "tick.json")

    def test_agent_install_refused_tools_and_user_site(self):
        self.refused("install", self.paths.roots()["tools"] / "runner.py")
        self.refused("install", Path(sysconfig_user_site()) / "x")
        self.refused("install", self.paths.roots()["scratch"] / "x.exe")

    def test_global_install_locations_refused(self):
        self.refused("write", self.paths.roots()["skills"] / "s" / "SKILL.md")
        self.refused("write", self.paths.roots()["kimi_home"] / "config.toml")

    def test_governor_may_write_state_custody_and_gov(self):
        gov = self.paths.ROLE_GOVERNOR
        self.resolve("write", self.paths.roots()["state"] / "control.db", role=gov)
        self.resolve("write", self.paths.roots()["custody"] / "K" / "r" / "x", role=gov)
        self.resolve("write", self.paths.roots()["gov"] / "code" / "g.py", role=gov)

    def test_loop_state_is_governor_only(self):
        target = self.paths.roots()["loop_state"] / "state-1" / "installed.json"
        exc = self.refused("write", target)
        self.assertEqual(exc.reason, "gov_only", exc)
        self.resolve("write", target, role=self.paths.ROLE_GOVERNOR)

    def test_ads_stream_path_refused_for_agent(self):
        scratch = self.paths.roots()["scratch"]
        for target in (scratch / "CLAUDE.md:evil",
                       scratch / "x.txt::$DATA",
                       scratch / "AGENTS.md:any"):
            with self.subTest(target=str(target)):
                exc = self.refused("write", target)
                self.assertEqual(exc.reason, "ads_path", exc)
                # The rule is not about the caller: a stream is never a
                # declared harness target, for any role.
                with self.assertRaises(self.paths.PathRefused):
                    self.paths.resolve("write", target, role=self.paths.ROLE_OWNER)

    def test_agent_ignores_environment_overrides(self):
        """A caller's environment cannot widen the agent's roots (STO-1).

        BVH_PATH_WT / BVH_ROOT are the owner's configuration; role="agent"
        resolves the fixed defaults, so the two targets below stay out of root.
        """
        windows_like = self.tmp / "windows"
        os.environ["BVH_PATH_WT"] = str(windows_like)
        target = windows_like / "System32" / "x.dll"
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve("write", target)
        self.assertEqual(ctx.exception.reason, "out_of_root", ctx.exception)
        # The owner's configured view does see it.
        self.paths.resolve("write", target, role=self.paths.ROLE_OWNER)

        os.environ["BVH_ROOT"] = str(self.tmp / "alt-harness")
        alt = self.tmp / "alt-harness" / "cache" / "x"
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve("write", alt)
        self.assertEqual(ctx.exception.reason, "out_of_root", ctx.exception)

    def test_owner_install_into_the_tool_root(self):
        self.resolve("install", self.paths.roots()["tools"] / "runner.py",
                     role=self.paths.ROLE_OWNER)

    def test_owner_explicit_override_root(self):
        override = self.tmp / "chosen"
        self.resolve("install", override / "runner.py",
                     role=self.paths.ROLE_OWNER, explicit_roots=(override,))

    def test_explicit_root_does_not_open_an_agent_write(self):
        override = self.tmp / "chosen"
        self.refused("install", override / "runner.py", explicit_roots=(override,))

    def test_read_is_allowed_everywhere(self):
        self.paths.resolve("read", self.paths.roots()["state"] / "control.db")
        self.paths.resolve("read", self.tmp / "whatever")

    def test_unknown_operation_is_a_value_error(self):
        with self.assertRaises(ValueError):
            self.paths.resolve("frobnicate", self.paths.roots()["scratch"] / "x")


class DirectWriteProbeTest(PathsEnv):
    def test_every_root_recorded(self):
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        records = self.paths.probe_roots(include_global=False)
        by_key = {r["root"]: r for r in records}
        for key in _WRITE_ROOT_KEYS:
            self.assertIn(key, by_key, key)
            rec = by_key[key]
            self.assertTrue(rec["write_attempted"])
            self.assertIn(rec["outcome"], ("possible", "refused", "unknown"))
            self.assertIn(rec["method"], ("write+delete", "write"))

    def test_global_probe_never_writes(self):
        records = self.paths.probe_roots(include_global=True)
        for rec in records:
            if rec["root"] in ("tools", "skills", "kimi_home", "claude_home"):
                self.assertFalse(rec["write_attempted"], rec)
                self.assertIn(rec["outcome"], ("possible", "refused", "unknown"))

    def test_every_probe_cleans_its_file(self):
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        self.paths.probe_roots(include_global=False)
        leftovers = [p for key in _WRITE_ROOT_KEYS
                     for p in self.paths.roots()[key].rglob(".bvh-probe-*")]
        self.assertEqual(leftovers, [])

    def test_channel_probe_records_each_transport(self):
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        records = {r["channel"]: r for r in self.paths.probe_channels()}
        for channel in ("claude", "kimi", "python-c", "global-claude-md",
                        "global-agents-md", "tools", "pip-user-site", "npm-prefix"):
            self.assertIn(channel, records, channel)
            self.assertIn(records[channel]["outcome"], ("possible", "refused", "unknown"))
            self.assertEqual(records[channel]["operation"], "write")
            self.assertTrue(records[channel]["method"])

    def test_channel_probe_never_writes_a_global_file(self):
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        records = self.paths.probe_channels()
        for rec in records:
            if rec["channel"].startswith("global-") or rec["channel"] in (
                    "tools", "pip-user-site", "npm-prefix", "claude", "kimi"):
                self.assertFalse(rec["write_attempted"], rec)


class WiringTest(PathsEnv):
    """The three consumers take their defaults from paths, not literals."""

    def test_runner_defaults_come_from_paths(self):
        tools = self.paths.roots()["tools"]
        tools.mkdir(parents=True)
        (tools / "delegate.py").write_text("# delegate\n", encoding="utf-8")
        runner = load_by_path(RUNNER_PY, "_runner_paths_under_test")
        old = os.environ.get("DELEGATE_PATH")
        os.environ.pop("DELEGATE_PATH", None)
        try:
            self.assertEqual(Path(runner.resolve_delegate(None)), tools / "delegate.py")
        finally:
            if old is not None:
                os.environ["DELEGATE_PATH"] = old

    def test_runner_scratch_default_follows_paths(self):
        runner = load_by_path(RUNNER_PY, "_runner_scratch_under_test")
        self.assertEqual(runner.scratch_root(), self.paths.roots()["scratch"])

    def test_install_defaults_come_from_paths(self):
        install = load_by_path(INSTALL_PY, "_install_paths_under_test")
        self.assertEqual(install.TOOL_DIR, self.paths.roots()["tools"])
        self.assertEqual(install.main([]), 0)
        self.assertTrue((self.paths.roots()["tools"] / "runner.py").is_file())
        self.assertTrue((self.paths.roots()["skills"] / "model-proctor" / "SKILL.md").is_file())

    def test_paths_cli_get(self):
        out = subprocess.run([sys.executable, str(PATHS_PY), "--get", "state"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), str(self.paths.roots()["state"]))

    def test_paths_cli_probe_json(self):
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        out = subprocess.run([sys.executable, str(PATHS_PY), "--probe",
                              "--no-global"], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual(len(payload), len(_WRITE_ROOT_KEYS))


def sysconfig_user_site():
    import site
    return site.getusersitepackages()


if __name__ == "__main__":
    unittest.main()
