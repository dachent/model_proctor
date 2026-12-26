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

#: module -> (the shipped instruction, the exact text it must carry)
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
    "packages/arguspilot/counts.py": (
        SKILL, "counts.py --corpus <corpus-dir> --script <script>"),
    "core/retroactive_audit.py": (
        SKILL, "retroactive_audit.py --records <records.json>"),
}

#: module -> (lane, the place that lane calls it from); it must be in STEP_DOC
OWED = {
    "core/assignment.py": ("WIRE-A", "gov/dispatch.py"),
    "core/conformance.py": ("WIRE-A", "gov/dispatch.py"),
    "core/plan_home.py": ("WIRE-A", "core/plan_publish.py"),
    "core/plan_publish.py": ("WIRE-A", "gov/dispatch.py"),
    "core/plan_watch.py": ("WIRE-A", "gov/tick.py"),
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
    "packages/arguspilot/dispatch_gate.py": ("WIRE-D", "S5 wires the kept checks into the bar evaluator"),
    "packages/arguspilot/artifact_acceptance.py": ("WIRE-D", "called by dispatch_gate"),
    "packages/arguspilot/jira_intake.py": ("WIRE-D", "called by dispatch_gate"),
    "packages/arguspilot/receipts/validate_receipt.py": (
        "WIRE-D", "called by dispatch_gate"),
    "packages/arguspilot/selected_set.py": ("WIRE-D", "called by dispatch_gate"),
    "packages/arguspilot/verify_board.py": ("WIRE-D", "called by selected_set"),
}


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
            out[_relative(path, root)] = path.stem
    return out


def imports_of(path):
    """Every module name a file imports or names as a `.py` path."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.update(node.module.split("."))
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and node.value.endswith(".py"):
            names.add(os.path.basename(node.value)[:-3])
    return names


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
        for name in imports_of(full):
            for candidate in by_name.get(name, ()):
                if candidate not in reached:
                    queue.append(candidate)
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

    def test_the_walker_sees_an_import_and_a_named_path(self):
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "used.py").write_text("x = 1\n", encoding="utf-8")
            (root / "core" / "spawned.py").write_text("x = 2\n", encoding="utf-8")
            (root / "core" / "dead.py").write_text("x = 3\n", encoding="utf-8")
            (root / "entry.py").write_text(
                "import used\nSCRIPT = \"core/spawned.py\"\n", encoding="utf-8")
            left = walk(root, entry_points=("entry.py",))
        self.assertEqual(left, ["core/dead.py"])


class TheTree(unittest.TestCase):
    def test_every_shipped_module_is_reached_named_or_owed(self):
        left = walk(ROOT, named=NAMED)
        named_left = [one for one in left if one in NAMED]
        owed_left = [one for one in left if one in OWED]
        unexplained = [one for one in left
                       if one not in NAMED and one not in OWED]
        self.assertEqual(unexplained, [],
                         "a shipped module nothing reaches: wire it, name the "
                         "exact command in the skill, or remove it")
        self.assertEqual(named_left, [],
                         "these are named but no entry point reaches them; add "
                         "the module to a caller or drop the name")
        self.assertEqual(sorted(owed_left), sorted(set(OWED) | set()),
                         "an owed module is reached now: drop it from the list")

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
