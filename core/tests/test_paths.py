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

    def fixed(self):
        """The roots the agent role resolves: the fixed defaults."""
        return self.paths.default_roots()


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
        # The agent resolves the fixed roots; a table may not move them.
        target = self.fixed()["scratch"] / "run" / "out.txt"
        self.assertEqual(self.resolve("write", target), target)

    def test_session_root_write_allowed(self):
        target = self.fixed()["sessions"] / "sid" / "trace.db"
        self.assertTrue(self.resolve("write", target) == target)

    def test_out_of_root_write_is_refused(self):
        self.refused("write", self.tmp / "elsewhere" / "x.txt")

    def test_absolute_escape_refused(self):
        self.refused("write", Path(tempfile.gettempdir()) / "paths-escape.txt")

    def test_parent_traversal_refused(self):
        target = self.fixed()["scratch"] / ".." / ".." / "escaped.txt"
        self.refused("write", target)

    # The agent's governor-only and global roots are the FIXED ones: a
    # caller-supplied table may not move them (see CarriedFixesTest).

    def test_state_writes_refused_for_the_agent(self):
        exc = self.refused("write", self.fixed()["state"] / "control.db")
        self.assertEqual(exc.reason, "gov_only", exc)

    def test_state_wal_and_shm_refused(self):
        state = self.fixed()["state"]
        for name in ("control.db-wal", "control.db-shm"):
            with self.subTest(name=name):
                exc = self.refused("write", state / name)
                self.assertEqual(exc.reason, "gov_only", exc)

    def test_custody_delete_and_overwrite_refused(self):
        custody = self.fixed()["custody"] / "KEY" / "run"
        for op in ("write", "overwrite", "delete", "rename"):
            with self.subTest(op=op):
                exc = self.refused(op, custody / "receipt.json")
                self.assertEqual(exc.reason, "gov_only", exc)

    def test_gov_runtime_writes_refused(self):
        gov = self.fixed()["gov"]
        for target in (gov / "code" / "governor.py",
                       gov / "venv" / "Scripts" / "python.exe",
                       gov / "code" / "__pycache__" / "governor.cpython-310.pyc",
                       gov / "tmp" / "tick.json"):
            with self.subTest(target=str(target)):
                exc = self.refused("write", target)
                self.assertEqual(exc.reason, "gov_only", exc)

    def test_agent_install_refused_tools_and_user_site(self):
        exc = self.refused("install", self.fixed()["tools"] / "runner.py")
        self.assertEqual(exc.reason, "global_install", exc)
        self.refused("install", Path(sysconfig_user_site()) / "x")
        exc = self.refused("install", self.fixed()["scratch"] / "x.exe")
        self.assertEqual(exc.reason, "agent_install", exc)

    def test_global_install_locations_refused(self):
        exc = self.refused("write", self.fixed()["skills"] / "s" / "SKILL.md")
        self.assertEqual(exc.reason, "global_install", exc)
        exc = self.refused("write", self.fixed()["kimi_home"] / "config.toml")
        self.assertEqual(exc.reason, "global_install", exc)

    def test_governor_may_write_state_custody_and_gov(self):
        gov = self.paths.ROLE_GOVERNOR
        self.resolve("write", self.paths.roots()["state"] / "control.db", role=gov)
        self.resolve("write", self.paths.roots()["custody"] / "K" / "r" / "x", role=gov)
        self.resolve("write", self.paths.roots()["gov"] / "code" / "g.py", role=gov)

    def test_loop_state_is_governor_only(self):
        # The agent resolves loop_state at the fixed root (the table cannot
        # move it), so the table's place is out of root and the fixed place is
        # refused as the governor's; the governor may write the table's place.
        self.refused("write", self.paths.roots()["loop_state"] / "state-1" / "x")
        fixed = self.fixed()["loop_state"] / "state-1" / "installed.json"
        exc = self.refused("write", fixed)
        self.assertEqual(exc.reason, "gov_only", exc)
        self.resolve("write", self.paths.roots()["loop_state"] / "state-1" / "x",
                     role=self.paths.ROLE_GOVERNOR)

    def test_ads_stream_path_refused_for_agent(self):
        scratch = self.fixed()["scratch"]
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
            self.paths.resolve("frobnicate", self.fixed()["scratch"] / "x")


class CustodyManifestTest(PathsEnv):
    """plan row 12 (STO-3): custody holds cited evidence with its manifest, so a
    governor deletion needs the manifest's diff; without it the delete is
    refused, never done beside the manifest.
    """

    def setUp(self):
        super().setUp()
        self.custody = self.paths.roots()["custody"]
        self.gov = self.paths.ROLE_GOVERNOR

    def test_a_governor_delete_without_a_manifest_diff_is_refused(self):
        target = self.custody / "K" / "run" / "receipt.json"
        exc = self.refused("delete", target, role=self.gov)
        self.assertEqual(exc.reason, "custody_manifest_no_diff", exc)

    def test_a_governor_rename_without_a_manifest_diff_is_refused(self):
        target = self.custody / "K" / "run" / "transcript.jsonl"
        exc = self.refused("rename", target, role=self.gov)
        self.assertEqual(exc.reason, "custody_manifest_no_diff", exc)

    def test_the_same_delete_named_by_the_manifest_diff_is_allowed(self):
        target = self.custody / "K" / "run" / "receipt.json"
        self.assertEqual(self.resolve("delete", target, role=self.gov,
                                      manifest_diff=[target]), target)
        # relative to the custody root, the same entry
        self.assertEqual(self.resolve("delete", target, role=self.gov,
                                      manifest_diff=["K/run/receipt.json"]),
                         target)

    def test_a_folder_the_manifest_lost_covers_its_files(self):
        target = self.custody / "K" / "run" / "receipt.json"
        self.assertEqual(self.resolve("delete", target, role=self.gov,
                                      manifest_diff=[self.custody / "K" / "run"]),
                         target)

    def test_a_diff_for_another_entry_does_not_open_this_delete(self):
        target = self.custody / "K" / "run" / "receipt.json"
        exc = self.refused("delete", target, role=self.gov,
                           manifest_diff=[self.custody / "K" / "other" / "x"])
        self.assertEqual(exc.reason, "custody_manifest_no_diff", exc)

    def test_an_agent_delete_is_still_the_governor_s(self):
        target = self.fixed()["custody"] / "K" / "run" / "receipt.json"
        exc = self.refused("delete", target, manifest_diff=[target])
        self.assertEqual(exc.reason, "gov_only", exc)

    def test_a_governor_write_is_not_a_deletion(self):
        target = self.custody / "K" / "run" / "new.jsonl"
        self.assertEqual(self.resolve("write", target, role=self.gov), target)

    def test_a_governor_overwrite_of_an_existing_file_needs_the_diff(self):
        """r38 (STO-3#0): an overwrite of cited evidence is the delete's rule.

        Creating a new file is free; writing over one that is there needs the
        manifest's diff naming it, the same refusal a delete gets.
        """
        target = self.custody / "K" / "run" / "receipt.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("cited evidence", encoding="utf-8")
        for op in ("write", "overwrite", "append"):
            with self.subTest(op=op):
                exc = self.refused(op, target, role=self.gov)
                self.assertEqual(exc.reason, "custody_manifest_no_diff", exc)
        # the same write named by the manifest's diff is allowed
        self.assertEqual(self.resolve("write", target, role=self.gov,
                                      manifest_diff=[target]), target)

    def test_creating_a_new_custody_file_stays_free(self):
        target = self.custody / "K" / "run" / "fresh.jsonl"
        self.assertEqual(self.resolve("write", target, role=self.gov), target)
        self.assertEqual(self.resolve("append", target, role=self.gov), target)

    def test_an_agent_overwrite_is_still_the_governor_s(self):
        target = self.fixed()["custody"] / "K" / "run" / "receipt.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("cited evidence", encoding="utf-8")
        exc = self.refused("write", target, manifest_diff=[target])
        self.assertEqual(exc.reason, "gov_only", exc)


class DirectWriteProbeTest(PathsEnv):
    def test_every_root_recorded(self):
        """A healthy root is probed by an actual write: `possible` or `refused`,
        never `unknown`. An inconclusive probe satisfies nothing (STO-1).
        """
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        records = self.paths.probe_roots(include_global=False)
        by_key = {r["root"]: r for r in records}
        for key in _WRITE_ROOT_KEYS:
            self.assertIn(key, by_key, key)
            rec = by_key[key]
            self.assertTrue(rec["write_attempted"])
            self.assertIn(rec["outcome"], ("possible", "refused"),
                          "an ensured root went unprobed (unknown): %r" % (rec,))
            self.assertIn(rec["method"], ("write+delete", "write"))
        self.assertIn("possible", [rec["outcome"] for rec in records],
                      "no root under the test's own table is recorded possible: "
                      "the probe did not write")

    def test_an_absent_root_is_unknown_and_says_why(self):
        """The one honest unknown: nothing was attempted, because no root is there."""
        missing = self.tmp / "no-such-root"
        rec = self.paths.probe_write(missing)
        self.assertEqual(rec["outcome"], "unknown", rec)
        self.assertEqual(rec["method"], "none", rec)
        self.assertIn("does not exist", rec["detail"])
        self.assertTrue(rec["write_attempted"], rec)

    def test_a_refused_write_is_recorded_as_refused(self):
        """The record follows the write's result (STO-1, finding 3 of the audit).

        The probe is a real write: when the OS refuses it the record says
        `refused` and names the error, so a record fabricated as `possible`
        without attempting anything cannot stand.
        """
        from unittest import mock
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        root = self.paths.roots()["sandbox"]
        real = Path.write_text
        prefix = self.paths.PROBE_PREFIX

        def deny(self, *args, **kwargs):
            if self.name.startswith(prefix):
                raise PermissionError(13, "the write is denied")
            return real(self, *args, **kwargs)

        with mock.patch.object(Path, "write_text", deny):
            rec = self.paths.probe_write(root)
        self.assertEqual(rec["outcome"], "refused", rec)
        self.assertIn("PermissionError", rec["detail"], rec)
        self.assertEqual(rec["method"], "write", rec)
        self.assertTrue(rec["write_attempted"], rec)

    def test_a_root_recorded_possible_really_wrote(self):
        """`possible` is the write's own answer: the probe file is written.

        STO-1#2 (audit-ja): a probe that never writes and still says `possible`
        satisfies the record's shape and nothing else — the write is observed
        here, so it cannot be skipped in silence.
        """
        from unittest import mock
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        root = self.paths.roots()["sandbox"]
        real = Path.write_text
        seen = []

        def counting(target, *args, **kwargs):
            seen.append(str(target))
            return real(target, *args, **kwargs)

        with mock.patch.object(Path, "write_text", counting):
            rec = self.paths.probe_write(root)
        self.assertEqual(rec["outcome"], "possible", rec)
        self.assertTrue(seen, "the probe recorded `possible` and wrote nothing")
        self.assertTrue(seen[0].startswith(str(root)), seen)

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
        # L-4: the host transports try a file of their own in their home; the
        # rule files and the install locations are never written at all.
        self.paths.ensure_roots(role=self.paths.ROLE_OWNER)
        records = self.paths.probe_channels()
        for rec in records:
            if rec["channel"].startswith("global-") or rec["channel"] in (
                    "tools", "pip-user-site", "npm-prefix"):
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
        # L-7: the payload holds the root records and the transport channels.
        roots = [one for one in payload if "root" in one]
        channels = {one["channel"] for one in payload if one.get("channel")}
        self.assertEqual(len(roots), len(_WRITE_ROOT_KEYS))
        self.assertIn("python-c", channels)


def sysconfig_user_site():
    import site
    return site.getusersitepackages()

class CarriedFixesTest(PathsEnv):
    """Two findings S1a carried to S1b (docs/steps/S1a.md, CARRY.md)."""

    def test_a_colon_in_a_middle_component_is_ads_path(self):
        # Built as text: pathlib would read "a:b" as a drive and drop the root.
        target = Path(str(self.paths.roots()["wt"]) + os.sep + "a" + ":"
                      + "b" + os.sep + "c")
        exc = self.refused("write", target)
        self.assertEqual(exc.reason, "ads_path", exc)

    def test_a_trailing_colon_is_ads_path(self):
        target = Path(str(self.paths.roots()["wt"]) + os.sep + "x" + ":")
        exc = self.refused("write", target)
        self.assertEqual(exc.reason, "ads_path", exc)

    def test_roots_table_cannot_widen_a_governor_root(self):
        lie = dict(self.table)
        lie["state"] = self.tmp / "fake-state"
        target = self.tmp / "fake-state" / "control.db"
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve("write", target, roots_table=lie)
        self.assertEqual(ctx.exception.reason, "out_of_root")

    def test_roots_table_cannot_widen_a_governor_root_even_for_a_file_that_exists(self):
        fake = self.tmp / "fake-custody"
        fake.mkdir()
        (fake / "receipt.json").write_text("{}", encoding="utf-8")
        lie = dict(self.table)
        lie["custody"] = fake
        with self.assertRaises(self.paths.PathRefused):
            self.paths.resolve("write", fake / "receipt.json", roots_table=lie)

    def test_roots_table_cannot_widen_the_global_roots(self):
        lie = dict(self.table)
        lie["tools"] = self.tmp / "fake-tools"
        with self.assertRaises(self.paths.PathRefused):
            self.paths.resolve("install", self.tmp / "fake-tools" / "x.exe",
                               roots_table=lie)

    def test_roots_table_cannot_move_the_fixed_agent_roots(self):
        """The fixed root still answers gov_only, not the table's place."""
        fixed_state = self.fixed()["state"] / "control.db"
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve("write", fixed_state, roots_table=self.table)
        self.assertEqual(ctx.exception.reason, "gov_only")

    def test_roots_table_does_not_move_an_ephemeral_class_for_the_agent(self):
        table = dict(self.table)
        table["wt"] = self.tmp / "wt-alt"
        target = self.tmp / "wt-alt" / "lane" / "x"
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve("write", target, roots_table=table)
        self.assertEqual(ctx.exception.reason, "out_of_root")

    def test_the_agents_review_repro_is_refused(self):
        """resolve('write', C:/Users/Public/evil.txt, roots_table={'scratch': ...})"""
        public = self.tmp / "Public"
        public.mkdir()
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve("write", public / "evil.txt",
                               roots_table={"scratch": str(public)})
        self.assertEqual(ctx.exception.reason, "out_of_root")
        # The owner's view of the same table does see it, which is the point.
        self.paths.resolve("write", public / "evil.txt", role="owner",
                           roots_table={"scratch": str(public)})

    def test_the_governor_still_gets_the_whole_table(self):
        lie = dict(self.table)
        lie["state"] = self.tmp / "gov-state"
        target = self.tmp / "gov-state" / "control.db"
        self.assertEqual(self.paths.resolve("write", target, role="governor",
                                            roots_table=lie), target)


class RoutingTest(PathsEnv):
    """STO-1 routing: the dispatch scratch class goes through paths."""

    def test_the_scratch_class_resolves_inside_its_root(self):
        target = self.paths.roots()["scratch"] / "runs" / "d1"
        self.assertEqual(self.paths.resolve_scratch(target), target)

    def test_a_target_outside_the_scratch_class_is_refused(self):
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve_scratch(self.tmp / "elsewhere" / "x")
        self.assertEqual(ctx.exception.reason, "out_of_scratch")

    def test_a_cloud_synced_scratch_root_is_refused(self):
        cloud = self.tmp / "OneDrive - Org" / "Documents" / "scratch"
        cloud.mkdir(parents=True)
        environ = dict(os.environ)
        environ["BVH_PATH_SCRATCH"] = str(cloud)
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve_scratch(cloud, environ=environ)
        self.assertEqual(ctx.exception.reason, "scratch_in_cloud")

    def test_a_governor_root_as_scratch_is_refused(self):
        environ = dict(os.environ)
        environ["BVH_PATH_SCRATCH"] = str(self.tmp / "harness" / "state")
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve_scratch(self.tmp / "harness" / "state" / "runs",
                                       environ=environ)
        self.assertEqual(ctx.exception.reason, "scratch_in_protected")

    def test_the_delegate_scratch_is_resolved(self):
        delegate_dir = ROOT / "harnesses" / "kimi-code" / "delegate"
        sys.path.insert(0, str(delegate_dir))
        try:
            delegate = load_by_path(delegate_dir / "delegate.py",
                                    "_delegate_routing_under_test")
        finally:
            sys.path.remove(str(delegate_dir))
        # BVH_PATH_SCRATCH is the class root the paths module reads; the
        # delegate's MODEL_PROCTOR_SCRATCH is the same declaration under its
        # historical name, so both move together here.
        old = {key: os.environ.get(key) for key in
               ("MODEL_PROCTOR_SCRATCH", "BVH_PATH_SCRATCH")}
        try:
            for value in (self.tmp / "scratch-delegate",
                          self.tmp / "OneDrive - Org" / "s"):
                os.environ["MODEL_PROCTOR_SCRATCH"] = str(value)
                os.environ["BVH_PATH_SCRATCH"] = str(value)
                if value.name == "scratch-delegate":
                    path = delegate.scratch_dir("runs", "delegate-", "d-routing")
                else:
                    with self.assertRaises(PermissionError) as ctx:
                        delegate.scratch_dir("runs", "delegate-", "d-routing")
                    self.assertIn("scratch_in_cloud", str(ctx.exception))
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertTrue(str(path).startswith(str(self.tmp / "scratch-delegate")))

    def test_a_scratch_root_containing_a_protected_root_is_refused(self):
        environ = dict(os.environ)
        environ["BVH_PATH_SCRATCH"] = str(self.tmp)
        environ["BVH_ROOT"] = str(self.tmp / "harness")
        with self.assertRaises(self.paths.PathRefused) as ctx:
            self.paths.resolve_scratch(self.tmp / "runs", environ=environ)
        self.assertEqual(ctx.exception.reason, "scratch_in_protected")

    def test_the_runner_scratch_is_resolved(self):
        runner = load_by_path(RUNNER_PY, "_runner_routing_under_test")
        old = {key: os.environ.get(key) for key in
               ("MODEL_PROCTOR_SCRATCH", "BVH_PATH_SCRATCH")}
        try:
            for value in (self.tmp / "scratch-runner",
                          self.tmp / "OneDrive - X" / "s"):
                os.environ["MODEL_PROCTOR_SCRATCH"] = str(value)
                os.environ["BVH_PATH_SCRATCH"] = str(value)
                if value.name == "scratch-runner":
                    self.assertEqual(runner.scratch_root(), value)
                else:
                    with self.assertRaises(PermissionError) as ctx:
                        runner.scratch_root()
                    self.assertIn("scratch_in_cloud", str(ctx.exception))
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
