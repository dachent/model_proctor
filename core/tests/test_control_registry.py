#!/usr/bin/env python3
"""core/control_registry.py: one literal marker, one registry, nothing ignored.

CTL-1. Round 2 adds the review's cases: a marker bound any other way, one id in
two modules, a check CLI with no marker, an entry point that is another module or
a path under the seed's own tree, a twin with the seed's inputs, and a control
that leaves the registry against the merge base.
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
MODULE = ROOT / "core" / "control_registry.py"

MODULE_TEXT = 'CONTROLS = ("ctl-x-one",)\n\n\ndef main():\n    return 0\n\n\nif __name__ == "__main__":\n    raise SystemExit(main())\n'
STUB_TEST = ('import unittest\n\n\nclass Stub(unittest.TestCase):\n'
             '    def test_ok(self):\n        pass\n')
CHECK_CLI = ('import sys\n\n\ndef main():\n    return 1\n\n\n'
             'if __name__ == "__main__":\n    sys.exit(main())\n')
EXEMPT = json.dumps({"schema": "bvh.control-exempt/1", "modules": []})
INVENTORY = json.dumps({"schema": "bvh.control-inventory/1",
                        "controls": [{"id": "ctl-x-one", "state": "live"}]})


def write_controls(tmp, entries, exempt=(), retired=()):
    """The one-file-per-module layout: registry/<module>.json, exempt/<module>.json."""
    base = Path(tmp) / "docs" / "controls"
    (base / "registry").mkdir(parents=True, exist_ok=True)
    (base / "exempt").mkdir(parents=True, exist_ok=True)
    grouped = {}
    for row in entries:
        grouped.setdefault(row.get("module", "tool.py"), []).append(row)
    for mod, rows in grouped.items():
        stem = str(mod).replace("/", "__").replace(".py", "")
        (base / "registry" / (stem + ".json")).write_text(
            json.dumps({"schema": "bvh.controls.registry/1", "module": mod,
                        "controls": rows}, indent=2), encoding="utf-8", newline="")
    for mod, reason in exempt:
        stem = str(mod).replace("/", "__").replace(".py", "")
        (base / "exempt" / (stem + ".json")).write_text(
            json.dumps({"schema": "bvh.controls.exempt/1", "module": mod,
                        "reason": reason}, indent=2), encoding="utf-8", newline="")
    (base / "retired.json").write_text(
        json.dumps({"schema": "bvh.controls.retired/1",
                    "controls": list(retired)}, indent=2), encoding="utf-8",
        newline="")


def load():
    spec = importlib.util.spec_from_file_location("_control_registry_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def entry(entry_id="ctl-x-one", **over):
    base = {
        "id": entry_id, "requirement": "CTL-1", "owner_step": "S4",
        "module": "tool.py", "state": "live",
        "entry_point": ["python", "{repo}/tool.py"],
        "seed": {"files": {"data.json": "BAD"}, "args": ["{tree}/data.json"],
                 "expect_exit": 1, "expect_code": "refused"},
        "twin": {"files": {"data.json": "GOOD"}, "args": ["{tree}/data.json"],
                 "expect_exit": 0},
        "acceptance_test": "core/tests/test_stub.py::Stub::test_ok",
    }
    base.update(over)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = Path(tempfile.mkdtemp(prefix="ctl1-"))
        (self.tmp / "core" / "tests").mkdir(parents=True)
        (self.tmp / "tool.py").write_text(MODULE_TEXT, encoding="utf-8", newline="")
        (self.tmp / "core" / "tests" / "test_stub.py").write_text(
            STUB_TEST, encoding="utf-8", newline="")
        (self.tmp / "docs" / "controls").mkdir(parents=True)
        self.write_registry([entry()])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_registry(self, entries, exempt=(), retired=()):
        write_controls(self.tmp, entries, exempt=exempt, retired=retired)

    def write_exempt(self, modules):
        write_controls(self.tmp, [entry()], exempt=[(row["path"], row["reason"])
                                                    for row in modules])

    def write_retired(self, rows):
        write_controls(self.tmp, [entry()], retired=rows)

    def check(self, base=None):
        return self.mod.check(root=self.tmp, local=True if base is None else False,
                              base=base)

    def module(self, name, text):
        (self.tmp / name).parent.mkdir(parents=True, exist_ok=True)
        (self.tmp / name).write_text(text, encoding="utf-8", newline="")


class SetEquality(Base):
    def test_the_clean_tree_is_green(self):
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["registered"], 1)

    def test_an_unregistered_control_turns_the_check_red(self):
        self.module("mod_b.py", 'CONTROLS = ("ctl-x-two",)\n')
        report = self.check()
        self.assertEqual(report["code"], "control_unregistered")
        self.assertEqual(report["unregistered"][0]["id"], "ctl-x-two")

    def test_a_registered_control_with_no_marker_turns_it_red(self):
        self.write_registry([entry(), entry("ctl-x-two", module="tool.py")])

        report = self.check()
        self.assertEqual(report["code"], "control_registry_dangling")
        self.assertEqual(report["dangling"], ["ctl-x-two"])

    def test_a_duplicate_id_is_refused(self):
        self.write_registry([entry(), entry()])
        report = self.check()
        self.assertEqual(report["code"], "control_registry_duplicate")

    def test_one_id_declared_by_two_modules_is_refused(self):
        self.module("mod_c.py", 'CONTROLS = ("ctl-x-one",)\n')
        report = self.check()
        self.assertEqual(report["code"], "control_marker_duplicate")


class Marker(Base):
    def _refused(self, text, label):
        self.module("core/mod_new.py", text)
        report = self.check()
        self.assertFalse(report["ok"], label)
        self.assertEqual(report["code"], "control_marker_not_literal", label)
        return report

    def test_an_annotated_binding_is_refused_not_ignored(self):
        self._refused('CONTROLS: tuple = ("ctl-new-a",)\n', "annotation")

    def test_a_tuple_call_is_refused(self):
        self._refused('CONTROLS = tuple(["ctl-new-a"])\n', "tuple(...)")

    def test_a_concatenation_is_refused(self):
        self._refused('_M = ("ctl-new-a",)\nCONTROLS = () + _M\n', "plus")

    def test_an_augmented_assignment_is_refused(self):
        self._refused('CONTROLS = ()\nCONTROLS += ("ctl-new-a",)\n', "plus-equals")

    def test_a_set_is_refused(self):
        self._refused('CONTROLS = {"ctl-new-a"}\n', "set")

    def test_an_fstring_element_is_refused(self):
        self._refused('X = "a"\nCONTROLS = (f"ctl-new-{X}",)\n', "f-string")

    def test_a_binding_inside_an_if_is_refused(self):
        self._refused('if True:\n    CONTROLS = ("ctl-new-a",)\n', "nested")

    def test_a_plain_literal_is_read(self):
        self.module("core/mod_plain.py", 'CONTROLS = ("ctl-new-a",)\n')
        report = self.check()
        self.assertEqual(report["code"], "control_unregistered")

    def test_an_unparsable_module_is_reported(self):
        self.module("core/broken.py", "CONTROLS = (\n")
        report = self.check()
        self.assertIn("control_marker_unparsable",
                      [row["code"] for row in report["problems"]])


class Exemptions(Base):
    def test_a_check_cli_without_markers_must_be_exempt(self):
        self.module("core/new_gate.py", CHECK_CLI)
        report = self.check()
        self.assertEqual(report["code"], "control_module_unregistered")
        self.assertIn("core/new_gate.py", report["problems"][0]["detail"])

    def test_an_exempt_check_cli_is_green(self):
        self.module("core/new_gate.py", CHECK_CLI)
        self.write_exempt([{"path": "core/new_gate.py", "reason": "a fixture"}])
        self.assertTrue(self.check()["ok"], self.check())

    def test_an_exempt_entry_that_no_longer_matches_is_refused(self):
        self.write_exempt([{"path": "core/gone.py", "reason": "stale"}])
        report = self.check()
        self.assertEqual(report["code"], "control_exempt_stale")

    def test_a_module_without_a_main_guard_is_not_a_check_cli(self):
        self.module("core/lib.py", "def helper():\n    return 1\n")
        self.assertTrue(self.check()["ok"], self.check())


class EntryPoint(Base):
    def test_a_seed_that_calls_the_gate_function_is_not_shipped(self):
        self.write_registry([entry(entry_point=["python", "-c", "import x"])])
        report = self.check()
        self.assertEqual(report["code"], "entry_point_not_shipped")

    def test_a_module_argument_is_not_a_shipped_entry_point(self):
        """A seed enters through the shipped CLI: the reason says so, not only the code."""
        self.write_registry([entry(entry_point=["python", "-m", "core.tool"])])
        report = self.check()
        self.assertEqual(report["code"], "entry_point_not_shipped")
        self.assertIn("a seed enters through the shipped CLI",
                      report["problems"][0]["detail"], report["problems"][0])

    def test_an_entry_point_under_the_seed_tree_is_refused(self):
        """A path under the seed's own tree is repository code: the reason says so."""
        self.write_registry([entry(entry_point=["python", "{tree}/tool.py"])])
        report = self.check()
        self.assertEqual(report["code"], "entry_point_not_shipped")
        self.assertIn("a path under the seed's own tree is not it",
                      report["problems"][0]["detail"], report["problems"][0])

    def test_the_entry_point_must_be_the_declared_module(self):
        self.module("other.py", 'CONTROLS = ()\n\n\nif __name__ == "__main__":\n'
                                '    raise SystemExit(0)\n')
        self.write_registry([entry(entry_point=["python", "{repo}/other.py"])])
        self.assertEqual(self.check()["code"], "entry_point_not_module")

    def test_a_sibling_directory_with_the_same_prefix_is_outside(self):
        sibling = self.tmp.parent / (self.tmp.name + "-sibling")
        sibling.mkdir()
        (sibling / "tool.py").write_text(MODULE_TEXT, encoding="utf-8")
        try:
            problem = self.mod.entry_point_problem(
                entry(entry_point=["python", str(sibling / "tool.py")]), self.tmp)
        finally:
            shutil.rmtree(sibling, ignore_errors=True)
        self.assertIsNotNone(problem)
        self.assertEqual(problem[0], "entry_point_not_shipped")


class Twin(Base):
    def test_a_twin_with_the_seed_inputs_is_refused(self):
        self.write_registry([entry(twin={"files": {"data.json": "BAD"},
                                         "args": ["{tree}/data.json"],
                                         "expect_exit": 0})])
        self.assertEqual(self.check()["code"], "twin_not_distinct")

    def test_a_twin_that_expects_a_failure_is_refused(self):
        self.write_registry([entry(twin={"files": {"data.json": "GOOD"},
                                         "args": ["{tree}/data.json"],
                                         "expect_exit": 1})])
        self.assertEqual(self.check()["code"], "twin_not_clean")


class Seeds(Base):
    def test_a_seed_without_a_code_is_refused(self):
        self.write_registry([entry(seed={"files": {"data.json": "BAD"},
                                         "args": ["{tree}/data.json"],
                                         "expect_exit": 1})])
        self.assertEqual(self.check()["code"], "seed_code_missing")

    def test_a_seed_that_supplies_its_own_argv_is_refused(self):
        self.write_registry([entry(seed={"files": {"data.json": "BAD"},
                                         "argv": ["python", "-c", "pass"],
                                         "expect_exit": 1,
                                         "expect_code": "refused"})])
        self.assertEqual(self.check()["code"], "seed_argv_not_allowed")


class Shape(unittest.TestCase):
    def test_an_entry_missing_its_seed_is_refused(self):
        mod = load()
        tmp = Path(tempfile.mkdtemp(prefix="ctl1-shape-"))
        try:
            (tmp / "core" / "tests").mkdir(parents=True)
            (tmp / "tool.py").write_text(MODULE_TEXT, encoding="utf-8", newline="")
            (tmp / "core" / "tests" / "test_stub.py").write_text(
                STUB_TEST, encoding="utf-8", newline="")
            broken = entry()
            del broken["seed"]
            write_controls(tmp, [broken])
            report = mod.check(root=tmp, local=True)
            self.assertEqual(report["code"], "control_registry_shape")
            self.assertIn("missing field(s) ['seed']",
                          [row["detail"] for row in report["problems"]])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _write_raw(self, tmp, controls):
        base = Path(tmp) / "docs" / "controls"
        (base / "registry").mkdir(parents=True, exist_ok=True)
        (base / "exempt").mkdir(parents=True, exist_ok=True)
        (base / "retired.json").write_text(
            json.dumps({"schema": "bvh.controls.retired/1", "controls": []}),
            encoding="utf-8", newline="")
        (base / "registry" / "tool.json").write_text(
            json.dumps({"schema": "bvh.controls.registry/1", "module": "tool.py",
                        "controls": controls}, indent=2),
            encoding="utf-8", newline="")

    def _module_tree(self, tmp):
        (tmp / "core" / "tests").mkdir(parents=True)
        (tmp / "tool.py").write_text(MODULE_TEXT, encoding="utf-8", newline="")
        (tmp / "core" / "tests" / "test_stub.py").write_text(
            STUB_TEST, encoding="utf-8", newline="")

    def test_an_entry_whose_id_is_a_list_is_refused_by_name(self):
        # A list id used to reach `seen.add` and raise TypeError: a traceback,
        # not a refusal. It is refused by name now.
        mod = load()
        tmp = Path(tempfile.mkdtemp(prefix="ctl1-listid-"))
        try:
            self._module_tree(tmp)
            self._write_raw(tmp, [dict(entry(), id=["ctl-x-one"])])
            report = mod.check(root=tmp, local=True)
            self.assertFalse(report["ok"])
            self.assertEqual(report["code"], "control_registry_shape")
            self.assertTrue(any("names no id" in row["detail"]
                                for row in report["problems"]), report["problems"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_an_entry_that_is_not_an_object_is_refused_by_name(self):
        mod = load()
        tmp = Path(tempfile.mkdtemp(prefix="ctl1-nonobj-"))
        try:
            self._module_tree(tmp)
            self._write_raw(tmp, ["ctl-x-one"])
            report = mod.check(root=tmp, local=True)
            self.assertEqual(report["code"], "control_registry_shape")
            self.assertTrue(any("must be an object" in row["detail"]
                                for row in report["problems"]), report["problems"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class MergeBase(unittest.TestCase):
    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_base_that_predates_the_registry_is_an_empty_history(self):
        mod = load()
        tmp = Path(tempfile.mkdtemp(prefix="ctl1-base-"))
        try:
            (tmp / "docs" / "controls").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(tmp)], check=True,
                           capture_output=True)
            subprocess.run(["git", "-C", str(tmp), "-c", "user.name=t",
                            "-c", "user.email=t@example.com", "add", "-A"],
                           check=True, capture_output=True)
            commit = subprocess.run(
                ["git", "-C", str(tmp), "-c", "user.name=t", "-c",
                 "user.email=t@example.com", "commit", "-qm", "no registry",
                 "--allow-empty"], check=True, capture_output=True, text=True)
            head = subprocess.run(["git", "-C", str(tmp), "rev-parse", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
            self.assertEqual(mod._base_ids(str(tmp), head), set())
            with self.assertRaises(mod.RegistryRefused) as ctx:
                mod._base_ids(str(tmp), "0" * 40)
            self.assertEqual(ctx.exception.code, "base_unreadable")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ShallowClone(unittest.TestCase):
    """B1: a base that is not in the history is a refusal, not a silent skip."""

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_depth_one_clone_refuses_until_the_base_is_fetched(self):
        mod = load()
        origin = Path(tempfile.mkdtemp(prefix="ctl1-origin-"))
        shallow = Path(tempfile.mkdtemp(prefix="ctl1-shallow-"))
        outside = Path(tempfile.mkdtemp(prefix="ctl1-outside-"))
        try:
            git = lambda args, cwd: subprocess.run(  # noqa: E731
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                 *args], cwd=cwd, capture_output=True, text=True)
            (origin / "docs" / "controls" / "registry").mkdir(parents=True)
            (origin / "docs" / "controls" / "exempt").mkdir(parents=True)
            (origin / "docs" / "controls" / "registry" / "tool.json").write_text(
                json.dumps({"schema": "bvh.controls.registry/1", "module": "tool.py",
                            "controls": [entry()]}), encoding="utf-8")
            (origin / "docs" / "controls" / "retired.json").write_text(
                json.dumps({"schema": "bvh.controls.retired/1", "controls": []}),
                encoding="utf-8")
            git(["init", "-q", "-b", "main", "."], origin)
            git(["add", "-A"], origin)
            git(["commit", "-qm", "the registry"], origin)
            base = git(["rev-parse", "HEAD"], origin).stdout.strip()
            git(["commit", "-q", "--allow-empty", "-m", "a later head"], origin)
            head = git(["rev-parse", "HEAD"], origin).stdout.strip()
            # `--depth` is honoured only for a URL, not for a local path.
            git(["clone", "-q", "--depth", "1", origin.as_uri(), str(shallow)],
                outside)
            # the base is not in the shallow clone: the check refuses and says so
            with self.assertRaises(mod.RegistryRefused) as ctx:
                mod._base_ids(str(shallow), base)
            self.assertEqual(ctx.exception.code, "base_unreadable")
            # fetching exactly that sha makes the comparison possible
            run = git(["fetch", "-q", "--depth=1", "origin", base], shallow)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(mod._base_ids(str(shallow), base), {"ctl-x-one"})
        finally:
            for path in (origin, shallow, outside):
                shutil.rmtree(path, ignore_errors=True)


class BaseResolution(unittest.TestCase):
    KEYS = ("BVH_BASE_SHA", "BVH_BASE_SHA_PUSH", "GITHUB_EVENT_NAME")

    def setUp(self):
        self.saved = {key: os.environ.get(key) for key in self.KEYS}
        self.repo = Path(tempfile.mkdtemp(prefix="ctl1-base-"))
        self.git = lambda args: subprocess.run(  # noqa: E731
            ["git", "-c", "user.name=t", "-c", "user.email=t@e", *args],
            cwd=self.repo, capture_output=True, text=True)
        self.git(["init", "-q", "-b", "main", "."])
        (self.repo / "a").write_text("1", encoding="utf-8")
        self.git(["add", "-A"])
        self.git(["commit", "-qm", "main"])
        self.head = self.git(["rev-parse", "HEAD"]).stdout.strip()

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.repo, ignore_errors=True)

    def env(self, **values):
        for key in self.KEYS:
            os.environ.pop(key, None)
        os.environ.update(values)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_zero_or_unreachable_before_falls_back_to_the_merge_base(self):
        # A *push* may fall back. The event name is set, not inherited: on a
        # pull-request run CI sets GITHUB_EVENT_NAME=pull_request, where the
        # fallback is forbidden, and this test used to fail there for that.
        mod = load()
        self.git(["branch", "-M", "origin/main"])
        self.git(["checkout", "-q", "-b", "feature"])
        (self.repo / "b").write_text("2", encoding="utf-8")
        self.git(["add", "-A"])
        self.git(["commit", "-qm", "feature"])
        self.env(**{"GITHUB_EVENT_NAME": "push", "BVH_BASE_SHA": "0" * 40,
                    "BVH_BASE_SHA_PUSH": "deadbeef" * 5})
        base, source, _code = mod.resolve_base(str(self.repo))
        self.assertIsNotNone(base, "the merge base with origin/main was used")
        self.assertEqual(source, "merge-base(origin/main, HEAD)")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_pull_request_base_that_is_unreachable_refuses_without_fallback(self):
        # On a pull request nothing stands in: the push head here *is* reachable,
        # and it must still not be used, because a fallback could compare against
        # a base with no registry and let a control vanish.
        mod = load()
        self.env(**{"GITHUB_EVENT_NAME": "pull_request",
                    "BVH_BASE_SHA": "0" * 40,
                    "BVH_BASE_SHA_PUSH": self.head})
        base, source, code = mod.resolve_base(str(self.repo))
        self.assertIsNone(base, "the pull request base is the only one that counts")
        self.assertEqual(source, "pr-base")
        self.assertEqual(code, "base_unreadable")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_pull_request_base_that_is_a_commit_is_the_base(self):
        mod = load()
        self.env(**{"GITHUB_EVENT_NAME": "pull_request",
                    "BVH_BASE_SHA": self.head,
                    "BVH_BASE_SHA_PUSH": "deadbeef" * 5})
        base, source, code = mod.resolve_base(str(self.repo))
        self.assertEqual(base, self.head)
        self.assertEqual(source, "pr-base")
        self.assertIsNone(code)


class MissingFiles(unittest.TestCase):
    def test_a_tree_without_a_registry_folder_is_refused(self):
        mod = load()
        import shutil as _shutil
        tmp = Path(tempfile.mkdtemp(prefix="ctl1-nodir-"))
        try:
            (tmp / "tool.py").write_text(MODULE_TEXT, encoding="utf-8", newline="")
            (tmp / "core" / "tests").mkdir(parents=True)
            (tmp / "core" / "tests" / "test_stub.py").write_text(
                STUB_TEST, encoding="utf-8", newline="")
            write_controls(tmp, [entry()])
            _shutil.rmtree(tmp / "docs" / "controls" / "registry")
            report = mod.check(root=tmp, local=True)
            self.assertEqual(report["code"], "registry_dir_missing")
        finally:
            _shutil.rmtree(tmp, ignore_errors=True)

    def test_a_missing_exempt_directory_is_a_refusal_with_a_code(self):
        mod = load()
        tmp = Path(tempfile.mkdtemp(prefix="ctl1-exempt-"))
        try:
            (tmp / "tool.py").write_text(MODULE_TEXT, encoding="utf-8", newline="")
            (tmp / "core" / "tests").mkdir(parents=True)
            (tmp / "core" / "tests" / "test_stub.py").write_text(
                STUB_TEST, encoding="utf-8", newline="")
            write_controls(tmp, [entry()])
            shutil.rmtree(tmp / "docs" / "controls" / "exempt")
            report = mod.check(root=tmp, local=True)
            self.assertFalse(report["ok"])
            self.assertEqual(report["code"], "control_exempt_shape")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Retirement(Base):
    def test_a_control_recorded_as_retired_may_not_stay_registered(self):
        write_controls(self.tmp, [entry()],
                       retired=[{"id": "ctl-x-one", "reason": "was replaced"}])
        self.assertEqual(self.check()["code"], "control_retired_shape")

    def test_a_retired_control_with_a_reason_is_listed(self):
        write_controls(self.tmp, [entry()],
                       retired=[{"id": "ctl-x-old", "reason": "replaced"}])
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["retired"][0]["id"], "ctl-x-old")

    def test_a_retired_control_without_a_reason_is_refused(self):
        write_controls(self.tmp, [entry()], retired=[{"id": "ctl-x-old"}])
        self.assertEqual(self.check()["code"], "control_retired_shape")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_deferred_control_prints_its_state_at_the_base(self):
        """A base with no registry folder: nothing is compared, and the note
        `base_without_registry` names the base."""
        subprocess.run(["git", "init", "-q", str(self.tmp)], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c",
                        "user.email=t@e", "commit", "-qm", "before", "--allow-empty"],
                       check=True, capture_output=True)
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        self.write_registry([entry(state="deferred",
                                   defer_reason="its owner lands it in wave 2")])
        report = self.check(base=base)
        self.assertEqual(report.get("demoted"), [])
        self.assertIn("base_without_registry",
                      [row["code"] for row in report.get("notes", [])])
        self.assertIn(base, report["notes"][0]["detail"])

    def test_a_demotion_needs_a_reason_that_is_a_sentence(self):
        self.write_registry([entry(state="deferred", defer_reason="later")])
        self.assertEqual(self.check()["code"], "control_demoted_without_reason")

    def test_a_deferred_control_needs_its_reason(self):
        self.write_registry([entry(state="deferred")])
        self.assertEqual(self.check()["code"], "control_demoted_without_reason")

    def test_a_deferred_control_with_its_reason_is_green(self):
        self.write_registry([entry(state="deferred",
                                   defer_reason="its owner lands it in wave 2")],
                            retired=[])
        report = self.check()
        self.assertEqual(report["deferred"], 1)


class Cli(Base):
    def test_the_cli_exits_one_on_an_unregistered_control(self):
        self.module("mod_b.py", 'CONTROLS = ("ctl-x-two",)\n')
        run = subprocess.run(
            [sys.executable, str(MODULE), "--check", "--root", str(self.tmp),
             "--local"],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["code"], "control_unregistered")


class Pending(Base):
    """docs/controls/pending.json: every control that is not live is a row here.

    A row that names a step the plan does not have, a module or a test that is
    not in the tree, an id that is registered anyway, or a row the base had and
    this tree dropped is a refusal of its own — and `--release` refuses any
    pending row at all.
    """

    ROW = {
        "id": "ctl-x-pending",
        "requirement": "STO-1",
        "module": "tool.py",
        "owner_step": "S4",
        "acceptance_test": "core/tests/test_stub.py::Stub::test_ok",
        "codes": [],
        "raises": "exit status",
        "reason": "the step that ships the command this control refuses through "
                  "has not been built yet, which is why the row exists",
    }

    def write_pending(self, rows):
        path = self.tmp / "docs" / "controls" / "pending.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Raw UTF-8, as the real file is written: an escaped \u201d would be ASCII
        # and would not exercise the reader's encoding at all.
        rows = [dict(self.ROW, **row) if "codes" not in row else row
                for row in rows]
        path.write_text(json.dumps({"schema": "bvh.controls.pending/1",
                                    "controls": rows}, indent=2,
                                   ensure_ascii=False),
                        encoding="utf-8", newline="")

    def test_a_good_pending_row_is_green_and_counted(self):
        self.write_pending([self.ROW])
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["pending"], 1)

    def test_a_pending_row_names_a_step_of_the_plan(self):
        self.write_pending([dict(self.ROW, owner_step="S99")])
        self.assertEqual(self.check()["code"], "pending_owner_unknown")

    def test_a_pending_row_names_a_module_in_the_tree(self):
        self.write_pending([dict(self.ROW, module="gone.py")])
        self.assertEqual(self.check()["code"], "pending_module_missing")

    def test_a_pending_row_names_a_test_that_exists(self):
        self.write_pending([dict(self.ROW,
                                 acceptance_test="core/tests/test_stub.py::Stub"
                                                 "::test_not_there")])
        self.assertEqual(self.check()["code"], "pending_test_missing")

    def test_a_test_named_in_the_text_but_not_defined_is_not_enough(self):
        # The name is in the file, as a comment; ast is the only proof.
        self.module("core/tests/test_stub.py", STUB_TEST +
                    "\n# def test_not_there(self): pass\n")
        self.write_pending([dict(self.ROW,
                                 acceptance_test="core/tests/test_stub.py::Stub"
                                                 "::test_not_there")])
        self.assertEqual(self.check()["code"], "pending_test_missing")

    def test_a_control_already_registered_may_not_be_pending(self):
        self.write_pending([dict(self.ROW, id="ctl-x-one")])
        self.assertEqual(self.check()["code"], "pending_registered")

    def test_a_pending_file_of_the_wrong_shape_is_refused(self):
        path = self.tmp / "docs" / "controls" / "pending.json"
        path.write_text(json.dumps({"schema": "bvh.controls.pending/1",
                                    "controls": [{"id": "ctl-x-pending"}]}),
                        encoding="utf-8", newline="")
        self.assertEqual(self.check()["code"], "pending_unreadable")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_pending_row_that_vanishes_is_refused(self):
        self.write_pending([self.ROW])
        subprocess.run(["git", "init", "-q", str(self.tmp)], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c",
                        "user.email=t@e", "add", "-A"], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c",
                        "user.email=t@e", "commit", "-qm", "with the row"],
                       check=True, capture_output=True)
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        self.write_pending([])
        self.assertEqual(self.check(base=base)["code"], "pending_vanished")

    def test_release_refuses_a_pending_row(self):
        self.write_pending([self.ROW])
        report = self.mod.check(root=self.tmp, local=True, release=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "release_refused")

    def test_release_refuses_a_deferred_row(self):
        self.write_registry([entry(state="deferred",
                                   defer_reason="its owner lands it in wave 2")])
        self.write_pending([])
        report = self.mod.check(root=self.tmp, local=True, release=True)
        self.assertEqual(report["code"], "release_refused")

    def test_release_is_green_when_nothing_is_pending(self):
        # The file is present and empty: --release needs it said, not omitted.
        self.write_pending([])
        report = self.mod.check(root=self.tmp, local=True, release=True)
        self.assertTrue(report["ok"], report)

    def test_release_without_the_pending_file_is_a_refusal(self):
        report = self.mod.check(root=self.tmp, local=True, release=True)
        self.assertEqual(report["code"], "pending_unreadable")

    def test_without_release_an_absent_file_is_no_rows(self):
        report = self.mod.check(root=self.tmp, local=True)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["pending"], 0)

    def test_a_duplicate_key_is_refused(self):
        path = self.tmp / "docs" / "controls" / "pending.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"schema": "bvh.controls.pending/1", '
                        '"schema": "bvh.controls.pending/1", "controls": []}',
                        encoding="utf-8", newline="")
        self.assertEqual(self.check()["code"], "pending_unreadable")

    def test_a_truncated_file_is_refused_not_read_as_empty(self):
        path = self.tmp / "docs" / "controls" / "pending.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"schema": "bvh.controls.pending/1", "controls": [',
                        encoding="utf-8", newline="")
        self.assertEqual(self.check()["code"], "pending_unreadable")

    def test_a_curly_quote_in_a_reason_passes(self):
        # The file is UTF-8; reading it as the console's code page would fail.
        self.write_pending([dict(self.ROW, reason=(
            "the plan says \u201cone path\u201d and this row names it, which needs "
            "twenty characters at least"))])
        report = self.check()
        self.assertTrue(report["ok"], report)

    def test_two_rows_with_one_id_are_refused(self):
        self.write_pending([self.ROW, dict(self.ROW)])
        self.assertEqual(self.check()["code"], "pending_shape")

    def test_a_reason_that_is_not_a_sentence_is_pending_shape(self):
        self.write_pending([dict(self.ROW, reason="later")])
        self.assertEqual(self.check()["code"], "pending_shape")

    def test_a_row_id_that_is_not_a_string_is_pending_shape(self):
        self.write_pending([dict(self.ROW, id=["ctl-x-pending"])])
        report = self.check()
        self.assertEqual(report["code"], "pending_shape")

    def test_a_row_with_no_codes_names_what_it_raises(self):
        self.write_pending([{key: value for key, value in self.ROW.items()
                             if key != "raises"}])
        report = self.check()
        self.assertEqual(report["code"], "pending_shape")
        self.assertTrue(any("raises" in problem.get("detail", "")
                            for problem in report["problems"]), report["problems"])

    def test_a_row_with_no_codes_and_its_exception_is_green(self):
        self.write_pending([dict(self.ROW, raises="LaneBlocked")])
        report = self.check()
        self.assertTrue(report["ok"], report)

    def test_an_unbuilt_row_that_names_a_test_is_refused(self):
        self.write_pending([dict(self.ROW, module=None)])
        self.assertEqual(self.check()["code"], "pending_test_missing")

    def test_a_nested_class_is_not_a_test_in_the_tree(self):
        self.module("core/tests/test_stub.py",
                    "import unittest\n\n\nclass Outer:\n"
                    "    class Stub(unittest.TestCase):\n"
                    "        def test_ok(self):\n            pass\n")
        self.write_pending([self.ROW])
        self.assertEqual(self.check()["code"], "pending_test_missing")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_deferred_registration_does_not_resolve_a_pending_row(self):
        self.write_pending([self.ROW])
        self.commit_tree("with the row")
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        # The row's control is now registered, but only as deferred.
        self.module("tool.py", MODULE_TEXT.replace(
            'CONTROLS = ("ctl-x-one",)',
            'CONTROLS = ("ctl-x-one", "ctl-x-pending")'))
        self.write_registry([entry(),
                             entry(entry_id="ctl-x-pending",
                                   state="deferred",
                                   defer_reason="its owner lands it in wave 2")])
        self.write_pending([])
        self.assertEqual(self.check(base=base)["code"], "pending_vanished")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_pending_file_without_rows_at_the_base_is_no_rows(self):
        self.commit_tree("no pending file")
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        self.write_pending([self.ROW])
        report = self.check(base=base)
        self.assertTrue(report["ok"], report)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_broken_pending_file_at_the_base_is_base_unreadable(self):
        path = self.tmp / "docs" / "controls" / "pending.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8", newline="")
        self.commit_tree("broken at the base")
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        self.write_pending([self.ROW])
        self.assertEqual(self.check(base=base)["code"], "base_unreadable")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_curly_quote_at_the_base_is_read_as_utf8(self):
        # S2-IF-5's crash: the base was decoded as the console's code page.
        self.write_pending([dict(self.ROW, reason=(
            "the base says “one path” and this row names it — ” "
            "is the byte cp1252 cannot decode — which needs twenty characters"))])
        self.commit_tree("with the curly quote")
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        report = self.check(base=base)
        self.assertTrue(report["ok"], report)

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_duplicate_key_at_the_base_is_base_unreadable(self):
        path = self.tmp / "docs" / "controls" / "pending.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"schema": "bvh.controls.pending/1", '
                        '"schema": "bvh.controls.pending/1", "controls": []}',
                        encoding="utf-8", newline="")
        self.commit_tree("duplicate key at the base")
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        self.write_pending([self.ROW])
        self.assertEqual(self.check(base=base)["code"], "base_unreadable")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_a_wrong_shape_at_the_base_is_base_unreadable(self):
        path = self.tmp / "docs" / "controls" / "pending.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([self.ROW]), encoding="utf-8", newline="")
        self.commit_tree("a list at the base")
        base = subprocess.run(["git", "-C", str(self.tmp), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        self.write_pending([self.ROW])
        self.assertEqual(self.check(base=base)["code"], "base_unreadable")

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_an_ls_tree_error_is_not_read_as_no_file(self):
        self.commit_tree("one commit")
        with self.assertRaises(self.mod.RegistryRefused) as ctx:
            self.mod._pending_at_base(str(self.tmp), "0" * 40)
        self.assertEqual(ctx.exception.code, "base_unreadable")

    def commit_tree(self, message):
        subprocess.run(["git", "init", "-q", str(self.tmp)], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c",
                        "user.email=t@e", "add", "-A"], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c",
                        "user.email=t@e", "commit", "-qm", message],
                       check=True, capture_output=True)


class FilesFrom(unittest.TestCase):
    """47: a file a seed names is repo-relative, tracked and pinned by digest."""

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="files-from-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "hook.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.tmp / "stray.sh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "hook.sh"],
                     ["-c", "user.name=t", "-c", "user.email=t@e", "commit",
                      "-qm", "one"]):
            subprocess.run(["git", "-C", str(self.tmp), *args], check=True,
                           capture_output=True)

    def codes(self, spec, root=None):
        mod = load()
        return [row["code"] for row in mod._seed_problems(
            "ctl-x", spec, "seed", str(self.tmp) if root is None else root)
            if row["code"].startswith("files_from")]

    def good(self):
        mod = load()
        digest = mod.source_digest((self.tmp / "hook.sh").read_bytes())
        return {"files_from": {".git/hooks/pre-push": "hook.sh"},
                "files_from_digest": {"hook.sh": digest}}

    def test_a_named_file_is_repo_relative_and_tracked(self):
        self.assertEqual(self.codes(self.good()), [])
        for source, code in (("/etc/hook.sh", "files_from_path"),
                             ("C:/hook.sh", "files_from_path"),
                             ("a\\hook.sh", "files_from_path"),
                             ("../hook.sh", "files_from_path"),
                             ("absent.sh", "files_from_missing"),
                             ("stray.sh", "files_from_untracked")):
            spec = self.good()
            spec["files_from"] = {".git/hooks/pre-push": source}
            self.assertIn(code, self.codes(spec), source)

    def test_one_digest_whatever_the_line_endings(self):
        """49: the digest is over CRLF-made-LF, or a checkout's spelling decides."""
        mod = load()
        lf = b"#!/bin/sh\nexit 0\n"
        crlf = b"#!/bin/sh\r\nexit 0\r\n"
        self.assertEqual(mod.source_digest(lf), mod.source_digest(crlf))
        self.assertNotEqual(mod.source_digest(lf),
                            mod.source_digest(b"#!/bin/sh\nexit 1\n"))

    def test_a_named_file_is_written_with_lf(self):
        """49: a hook written from a CRLF checkout still runs on Linux."""
        import hashlib
        (self.tmp / "crlf.sh").write_bytes(b"#!/bin/sh\r\nexit 0\r\n")
        for args in (["add", "crlf.sh"],
                     ["-c", "user.name=t", "-c", "user.email=t@e", "commit",
                      "-qm", "crlf"]):
            subprocess.run(["git", "-C", str(self.tmp), *args], check=True,
                           capture_output=True)
        mod = load()
        spec = {"files_from": {".git/hooks/pre-push": "crlf.sh"},
                "files_from_digest": {"crlf.sh": hashlib.sha256(
                    b"#!/bin/sh\nexit 0\n").hexdigest()}}
        import seed_runner
        tree = seed_runner.build_tree(str(self.tmp / "tree"), spec, str(self.tmp))
        with open(os.path.join(tree, ".git", "hooks", "pre-push"), "rb") as fh:
            self.assertEqual(fh.read(), b"#!/bin/sh\nexit 0\n")

    def test_a_changed_named_file_does_not_leave_the_row_standing(self):
        spec = self.good()
        (self.tmp / "hook.sh").write_text("#!/bin/sh\nexit 1\n",
                                          encoding="utf-8")
        self.assertIn("files_from_changed", self.codes(spec))

    def test_no_root_no_files_from(self):
        mod = load()
        rows = mod._seed_problems("ctl-x", self.good(), "seed", None)
        self.assertIn("files_from_no_root", [row["code"] for row in rows])


class RealRegistry(unittest.TestCase):
    def test_this_repository_registry_matches_the_tree(self):
        mod = load()
        report = mod.check(root=ROOT, local=True)
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertGreaterEqual(report["registered"], 60)
        self.assertEqual(report["unregistered_count"], 0)
        self.assertEqual(report["dangling_count"], 0)


if __name__ == "__main__":
    unittest.main()
