"""Every shipped module is reached, named by a shipped instruction, or owed.

The lead's ruling of 2026-12-25 (a tested check that nothing calls is not a
check):

  * **reached** — a shipped entry point really uses it: the governor
    (`gov/tick.py`), the operator verbs (`ops.py`), the installer
    (`gov/install_release.py`, `scripts/install.py`), another reached module, or a
    CI step that judges the repository itself (`--check`, `ab_spec before_b`,
    `produce`);
  * **named** — a shipped instruction the lane loads names the exact command and
    the moment it is owed (`AGENTS.md`, the model-proctor skill). The test reads
    the file and the text, so a name that was edited away is red;
  * **owed** — another lane's module, with the place that lane calls it from,
    listed in `docs/steps/WIRE-B.md`; the test prints the count, and it must be
    zero at the merge.

A registry row is **not** a caller: `core/seed_runner.py` runs a module's own
refusal on an invented input, which is its test. The first test proves the walker
sees exactly that — a module with a live registry row and no caller is reported.

Run: python -m unittest discover -s core/tests -v
"""
import ast
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ("core", "packages/arguspilot")
SKIP_PARTS = ("tests", "fixtures", "__pycache__")
#: The shipped entry points an agent or the installer runs (AGENTS.md, the
#: installer, the governor). Every one of them is a real use.
ENTRY_POINTS = (
    "packages/arguspilot/gov/tick.py",
    "packages/arguspilot/ops.py",
    "packages/arguspilot/gov/install_release.py",
    "packages/arguspilot/console.py",
    "scripts/install.py",
    "harnesses/kimi-code/loop/loopctl.py",
    "harnesses/kimi-code/wirewatch/evaluator.py",
    "harnesses/kimi-code/delegate/delegate.py",
    "harnesses/kimi-code/runner/runner.py",
)
CI_COMMAND = re.compile(r"python(?:3)?\s+([\w./-]+\.py)")
SKILL = "harnesses/kimi-code/skill/model-proctor/SKILL.md"
STEP_DOC = "docs/steps/WIRE-B.md"

#: A `.py` path a shipped file *starts*, reviewed one by one: (caller, path, the
#: exact line that must still be in the caller). Nothing else counts a path
#: string: a module named as a label in a table (doctor's `module` column) is not
#: a caller, and an import proves loading, not calling.
PATH_CALLERS = (
    ("packages/arguspilot/views.py", "packages/arguspilot/gov/wal.py",
     'path = Path(__file__).resolve().parent / "gov" / "wal.py"'),
    ("packages/arguspilot/gov/install_release.py",
     "packages/arguspilot/console.py",
     'console = folder / "packages" / "arguspilot" / "console.py"'),
    # the runner resolves the shared task schema beside itself or at the root
    ("harnesses/kimi-code/runner/runner.py", "core/task_schema.py",
     'candidates.append(here.parents[2] / "core" / "task_schema.py")'),
    # jira_plan's publish gate starts the stand-in scanner by path; a missing one
    # refuses every publish (the port's fail-closed rule)
    ("packages/arguspilot/jira_plan.py", "packages/arguspilot/stubs/phi_scan.py",
     'PHI_SCANNER = ROOT / "stubs" / "phi_scan.py"'),
    # the runner's managed mode verifies the governor's assignment from its text
    ("harnesses/kimi-code/runner/runner.py", "core/assignment.py",
     'candidates.append(here.parents[2] / "core" / "assignment.py")'),
    # the delegate seeds the child home from the shared pins
    ("harnesses/kimi-code/delegate/delegate.py", "core/skill_pins.py",
     'pin_record = _core_module("skill_pins").seed('),
)
NAMED = {
    "packages/arguspilot/run_lease.py": (
        SKILL, "run_lease.py start --kind suite --owner <you>"),
    "packages/arguspilot/falsifier.py": (
        SKILL, "falsifier.py check --claims <claims.json>"),
    "packages/arguspilot/perf_claim.py": (
        SKILL, "perf_claim.py check --claim <claim.json> --store <control.db>"),
    "core/traceability_report.py": (
        SKILL, "traceability_report.py --plan <plan.md>"),
    "core/gate_calibration.py": (
        SKILL, "gate_calibration.py --record <record.json>"),
    "core/conformance.py": (
        SKILL, "conformance.py --interface <name> --adapter <path.py:Class>"),
    "packages/arguspilot/counts.py": (
        SKILL, "counts.py --corpus <corpus-dir> --script <script>"),
    "core/retroactive_audit.py": (
        SKILL, "retroactive_audit.py --records <records.json>"),
}

#: module -> (lane, the place that lane calls it from); it must be in STEP_DOC
OWED = {
    "core/plan_home.py": ("WIRE-A", "core/plan_publish.py"),
    "core/plan_publish.py": ("WIRE-A", "gov/dispatch.py"),
    "core/plan_watch.py": ("WIRE-A", "gov/tick.py"),
    "core/readiness.py": ("WIRE-A", "gov/dispatch.py"),
    "core/settings_preflight.py": ("WIRE-A", "gov/dispatch.py"),
    "core/usage_log.py": ("WIRE-A", "gov/tick.py"),
    "core/incidents_migrate.py": ("WIRE-A", "plan_publish and plan_watch"),
    "packages/arguspilot/closure_drift.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/closure_scope.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/council.py": ("WIRE-A", "core/plan_publish.py"),
    "packages/arguspilot/bar/train.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/claim_detector.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/standing_rules.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/gov/alarm.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/gov/probes.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/gov/stop.py": ("WIRE-A", "gov/tick.py"),
    "packages/arguspilot/gov/worker.py": ("WIRE-A", "gov/dispatch.py"),
}

#: The ported step's own modules, without a data source in this build. Their
#: removal is the **owner's** decision, so they are parked, by name, with the
#: reason and the owner's queue item. A seventh needs this literal changed.
PARKED = {
    "packages/arguspilot/dispatch_gate.py":
        "S-IMP's dispatch checks need a bar manifest, a task declaration and a "
        "worktree to judge; this build has no source for them — owner queue item 10",
    "packages/arguspilot/artifact_acceptance.py":
        "called by dispatch_gate, which has no data source here — owner queue item 10",
    "packages/arguspilot/jira_intake.py":
        "the ported intake record needs a live tracker read; no source here — "
        "owner queue item 10",
    "packages/arguspilot/receipts/validate_receipt.py":
        "called by dispatch_gate; receipts in this build come from the "
        "governor's own store — owner queue item 10",
    "packages/arguspilot/selected_set.py":
        "the derived sprint set needs a tracker search; no source here — "
        "owner queue item 10",
    "packages/arguspilot/verify_board.py":
        "called by selected_set; no source here — owner queue item 10",
}

#: Modules proposed for removal: nothing calls them and no shipped instruction
#: names them. A removal is the merge turn's act; the test fails if one goes
#: without the entry going too.
TO_REMOVE = {}


def _relative(path, root):
    return str(Path(path).relative_to(root)).replace("\\", "/")


def shipped_modules(root):
    """{module path relative to root: module name} for the shipped trees."""
    out = {}
    for folder in SHIPPED:
        for path in sorted((root / folder).rglob("*.py")):
            parts = path.relative_to(root).parts
            if any(part in SKIP_PARTS for part in parts):
                continue
            if path.name == "__init__.py":
                continue          # a package marker, not a module with a caller
            out[_relative(path, root)] = path.stem
    return out


def imports_of(path, root, by_name):
    """The modules a file loads. An import proves loading, not calling.

    `import a.b.c` names the module `c`; the parts of a dotted name are not
    modules of their own. `from a import b` names `b` only when `b` is a module
    **of that package** (a file `b.py` beside the module `a`), so a function or a
    constant that happens to share a module's name is not a caller. A `.py` path
    counts only from `PATH_CALLERS`, never from text.
    """
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return set()
    names = set()
    here = Path(path).resolve().parent
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                last = alias.name.split(".")[-1]
                if last in by_name:
                    names.add(last)
        elif isinstance(node, ast.ImportFrom):
            last = str(node.module or "").split(".")[-1]
            if last in by_name:
                names.add(last)
            base = _package_dir(node.module or "", here, root)
            for alias in node.names:
                if alias.name == "*":
                    continue
                if base is not None and (base / (alias.name + ".py")).is_file():
                    names.add(alias.name)
                elif base is None and node.level > 0 and alias.name in by_name:
                    names.add(alias.name)
    return names


def _package_dir(module, here, root):
    """The package a `from <module> import <name>` resolves `<name>` against.

    Only a real package (`__init__.py`) resolves its names to modules of its own
    folder; a flat module's names are its attributes, whatever they are called.
    """
    parts = [one for one in str(module).split(".") if one]
    if not parts:
        return here if (here / "__init__.py").is_file() else None
    bases = [here, root / "core", root / "packages" / "arguspilot",
             root / "packages" / "arguspilot" / "gov"]
    for base in bases:
        candidate = base.joinpath(*parts)
        if candidate.is_dir() and (candidate / "__init__.py").is_file():
            return candidate
    return None


def ci_entry_points(root):
    """Every `python <file>.py` a workflow runs: a CI step that judges the tree."""
    found = set()
    folder = root / ".github" / "workflows"
    for path in sorted(folder.glob("*.yml")) if folder.is_dir() else ():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            for name in CI_COMMAND.findall(line):
                found.add(os.path.normpath(name).replace("\\", "/"))
    return found


def walk(root, entry_points=None, named=()):
    """The shipped modules no entry point reaches; `named` are reached by rule."""
    modules = shipped_modules(root)
    by_name = {}
    for module, name in modules.items():
        by_name.setdefault(name, []).append(module)
    roots = [one for one in (entry_points if entry_points is not None
                             else ENTRY_POINTS) if (root / one).is_file()]
    roots += [one for one in ci_entry_points(root) if (root / one).is_file()]
    queue = list(roots) + [one for one in named if one in modules]
    reached = set()
    while queue:
        current = queue.pop()
        if not current.endswith(".py"):
            continue
        full = root / current
        if not full.is_file() or current in reached:
            continue
        reached.add(current)
        for name in imports_of(full, root, by_name):
            for candidate in by_name.get(name, ()):
                if candidate not in reached:
                    queue.append(candidate)
    for caller, target, line in PATH_CALLERS:
        if caller in reached and (root / caller).is_file():
            if line in (root / caller).read_text(encoding="utf-8"):
                reached.add(target)
    return [one for one in sorted(modules) if one not in reached]


class Walker(unittest.TestCase):
    def test_a_live_registry_row_is_not_a_caller(self):
        """The guard's own first red case (the lead's ruling)."""
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "only_row.py").write_text(
                "CONTROLS = (\"ctl-x\",)\n", encoding="utf-8")
            registry = root / "docs" / "controls" / "registry"
            registry.mkdir(parents=True)
            (registry / "only_row.json").write_text(json.dumps({
                "schema": "bvh.controls.registry/1", "module": "core/only_row.py",
                "controls": [{"id": "ctl-x", "state": "live",
                              "entry_point": ["python",
                                              "{repo}/core/only_row.py"]}]}),
                encoding="utf-8")
            (root / "core" / "reached.py").write_text(
                "x = 1\n", encoding="utf-8")
            (root / "entry.py").write_text("import reached\n", encoding="utf-8")
            left = walk(root, entry_points=("entry.py",))
        self.assertEqual(left, ["core/only_row.py"],
                         "a registry row, a test or an unused file is not a use")
        self.assertIn("core/only_row.py", left)

    def test_a_module_named_as_a_label_in_a_table_is_not_a_caller(self):
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "labelled.py").write_text("x = 1\n",
                                                       encoding="utf-8")
            (root / "entry.py").write_text(
                "ROWS = ({\"module\": \"core/labelled.py\"},)\n", encoding="utf-8")
            left = walk(root, entry_points=("entry.py",))
        self.assertEqual(left, ["core/labelled.py"])

    def test_a_function_that_shares_a_modules_name_is_not_a_caller(self):
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "frame.py").write_text("x = 1\n", encoding="utf-8")
            (root / "core" / "tools.py").write_text(
                "def frame():\n    return 1\n", encoding="utf-8")
            (root / "entry.py").write_text(
                "from tools import frame\nframe()\n", encoding="utf-8")
            left = walk(root, entry_points=("entry.py",))
        self.assertEqual(left, ["core/frame.py"],
                         "the name is a function of tools, not the module frame")

    def test_the_reviewed_path_list_still_names_its_line(self):
        for caller, target, line in PATH_CALLERS:
            self.assertTrue((ROOT / caller).is_file(), caller)
            self.assertIn(line, (ROOT / caller).read_text(encoding="utf-8"),
                          "%s no longer starts %s" % (caller, target))

    def test_the_walker_sees_an_import_and_not_a_path_string(self):
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "used.py").write_text("x = 1\n", encoding="utf-8")
            (root / "core" / "spawned.py").write_text("x = 2\n", encoding="utf-8")
            (root / "core" / "dead.py").write_text("x = 3\n", encoding="utf-8")
            (root / "entry.py").write_text(
                "import used\nSCRIPT = \"core/spawned.py\"\n", encoding="utf-8")
            left = walk(root, entry_points=("entry.py",))
        self.assertEqual(left, ["core/dead.py", "core/spawned.py"],
                         "a path string is not a caller")


class TheTree(unittest.TestCase):
    def test_every_shipped_module_is_reached_named_or_owed(self):
        left = walk(ROOT, named=NAMED)
        named_left = [one for one in left if one in NAMED]
        owed_left = [one for one in left if one in OWED]
        parked_left = [one for one in left if one in PARKED]
        unexplained = [one for one in left
                       if one not in NAMED and one not in OWED
                       and one not in PARKED and one not in TO_REMOVE]
        self.assertEqual(unexplained, [],
                         "a shipped module nothing reaches: wire it, name the "
                         "exact command in the skill, or remove it")
        self.assertEqual(named_left, [],
                         "these are named but no entry point reaches them; add "
                         "the module to a caller or drop the name")
        self.assertEqual(sorted(owed_left), sorted(OWED),
                         "an owed module is reached now: drop it from the list")
        self.assertEqual(sorted(parked_left), sorted(PARKED),
                         "a parked module is reached now: drop it from PARKED")
        removed = [one for one in left if one in TO_REMOVE]
        self.assertEqual(sorted(removed), sorted(TO_REMOVE),
                         "a removal happened: drop its entry from TO_REMOVE")

    def test_the_parked_six_are_the_port_and_name_the_owner_item(self):
        self.assertEqual(len(PARKED), 6, "a seventh parked module needs the owner")
        for module, reason in sorted(PARKED.items()):
            self.assertTrue(module.startswith("packages/arguspilot/"), module)
            self.assertIn("owner queue item 10", reason, module)

    def test_a_name_is_a_command_and_a_moment_in_the_skill(self):
        for module, (document, text) in sorted(NAMED.items()):
            path = ROOT / document
            self.assertTrue(path.is_file(), document)
            body = path.read_text(encoding="utf-8")
            self.assertIn(text, body, "%s does not name %s" % (document, module))
        skill = (ROOT / SKILL).read_text(encoding="utf-8")
        self.assertIn("and here is when", skill,
                      "the section says when each command is owed")

    def test_an_owed_module_names_its_lane_and_place_in_the_step_doc(self):
        doc = (ROOT / STEP_DOC).read_text(encoding="utf-8")
        for module, (lane, place) in sorted(OWED.items()):
            self.assertIn(module, doc, module)
            self.assertIn(place, doc, "%s names no place" % module)
            self.assertIn(lane, doc, "%s names no lane" % module)

    def test_a_new_module_with_no_caller_is_red(self):
        """The rule states itself: an unlisted module in the real tree is red."""
        left = walk(ROOT, named=NAMED)
        invented = "core/just_added.py"
        if (ROOT / invented).is_file():
            self.skipTest("the invented path exists on this tree")
        self.assertNotIn(invented, left)
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            for folder in SHIPPED:
                (root / folder).mkdir(parents=True)
            (root / "core" / "just_added.py").write_text("x = 1\n",
                                                         encoding="utf-8")
            self.assertIn("core/just_added.py",
                          walk(root, entry_points=(), named=()))


if __name__ == "__main__":
    unittest.main()
