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
    # PLN-2's planner starts the council against the shipped file itself
    ("packages/arguspilot/gov/planner.py", "packages/arguspilot/council.py",
     'council = Path(__file__).resolve().parents[1] / "council.py"'),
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
    "core/serial_run.py": (
        SKILL, "core/serial_run.py --repo <target> --list "
               "docs/controls/serial.json"),
    "core/conformance.py": (
        SKILL, "conformance.py --interface <name> --adapter <path.py:Class>"),
    "packages/arguspilot/counts.py": (
        SKILL, "counts.py --corpus <corpus-dir> --script <script>"),
    "core/retroactive_audit.py": (
        SKILL, "retroactive_audit.py --records <records.json>"),
    "packages/arguspilot/live_conformance.py": (
        SKILL, "live_conformance.py --live --site <site> "
               "--project <test project>"),
    "packages/arguspilot/bitbucket_conformance.py": (
        SKILL, "bitbucket_conformance.py --live --repo "
               "<workspace>/<repository> --pr <number>"),
}

#: module -> (lane, the place that lane calls it from); it must be in STEP_DOC.
#: Empty at this merge: `usage_log` and `bar/train` are reached by the tick's own
#: upkeep, and the council is started by the planner by path (PLN-2).
OWED = {}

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
    roots = _roots(root, entry_points)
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


def _roots(root, entry_points=None):
    roots = [one for one in (entry_points if entry_points is not None
                             else ENTRY_POINTS) if (root / one).is_file()]
    roots += [one for one in ci_entry_points(root) if (root / one).is_file()]
    return roots


# -- CTL-1[6]: a call whose value is thrown away is not a use ----------------
#
# The walker above counts a *call*. A module can be called and still change
# nothing: a caller that ignores the return value uses the module for its side
# effect only, and a check whose answer is a return value does nothing at all
# there. R11 refuses such a module unless the registry declares the delta it
# makes (the A/B case that would change if it ran), or names why no delta
# applies. What is decidably a use, and what is not:
#
#   * a call whose value is consumed (assigned, returned, compared, passed) is
#     a use;
#   * a call standing alone as a statement drops the value — a use only when the
#     module's signal is an exception, which a `try` around it states;
#   * `import m`, `m.f()`, `from m import f`, `f()` count only while no
#     enclosing scope rebinds `m`/`f` (a local `ledger = Ledger()` is not the
#     module `ledger`); a rebinding makes the site undecided, never a call;
#   * an import inside a function is not resolved here (undecided);
#   * a result assigned to a name nothing reads is not followed (undecided).

def _scope_stores(body):
    """Names one scope stores, not descending into a nested function's body."""
    out = set()
    stack = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            out.add(node.id)
        stack.extend(ast.iter_child_nodes(node))
    return out


def _function_locals(node):
    names = set()
    args = getattr(node, "args", None)
    if args is not None:
        for one in (list(getattr(args, "posonlyargs", ())) + list(args.args)
                    + list(args.kwonlyargs)):
            names.add(one.arg)
        if args.vararg:
            names.add(args.vararg.arg)
        if args.kwarg:
            names.add(args.kwarg.arg)
    body = node.body if isinstance(node.body, list) else [node.body]
    return names | _scope_stores(body)


def _module_bindings(tree, path, root, by_name):
    """(name -> (kind, module, attr)) for module-level imports, plus the shadow set."""
    imports = {}
    shadow = _scope_stores([one for one in tree.body
                            if not isinstance(one, (ast.Import, ast.ImportFrom))])
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                name = alias.name.split(".")[-1]
                local = alias.asname or alias.name.split(".")[0]
                if name in by_name:
                    imports.setdefault(local, ("module", name, None))
        elif isinstance(stmt, ast.ImportFrom):
            base = str(stmt.module or "")
            package = _package_dir(base, Path(path).parent, root)
            base_last = base.split(".")[-1]
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                if package is not None and (package / (alias.name + ".py")).is_file():
                    imports.setdefault(local, ("module", alias.name, None))
                elif base_last in by_name:
                    imports.setdefault(local, ("attr", base_last, alias.name))
    return imports, shadow


def _defs_of(root, path):
    try:
        tree = ast.parse((Path(root) / path).read_text(encoding="utf-8",
                                                       errors="replace"))
    except (OSError, SyntaxError):
        return set()
    return {node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef))}


def calls_of(path, root, by_name, defs):
    """The calls one file makes into tree modules: [(module, function, used)]."""
    try:
        tree = ast.parse((Path(root) / path).read_text(encoding="utf-8",
                                                       errors="replace"))
    except (OSError, SyntaxError):
        return []
    imports, shadow = _module_bindings(tree, path, root, by_name)
    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        local = attr = None
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            local, attr = func.value.id, func.attr
        elif isinstance(func, ast.Name):
            one = imports.get(func.id)
            if one and one[0] == "attr":
                local, attr = func.id, one[2]
        if local is None:
            continue
        one = imports.get(local)
        if one is None:
            continue
        scopes, current = [], parent.get(node)
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef,
                                    ast.Lambda)):
                scopes.append(current)
            current = parent.get(current)
        if local in shadow or any(local in _function_locals(f) for f in scopes):
            continue          # undecided: the name is not the module here
        module, name = one[1], attr
        files = by_name.get(module, ())
        if not files or not any(name in defs.get(one_path, ())
                                for one_path in files):
            continue
        used = not isinstance(parent.get(node), ast.Expr)
        out.append((files[0], name, used))
    return out


def scanned_files(root, entry_points=None, named=()):
    """The shipped files a use may stand in: reached modules and the roots."""
    modules = shipped_modules(root)
    unnamed = walk(root, entry_points=entry_points, named=named)
    return sorted(set(modules) - set(unnamed) | set(_roots(root, entry_points))
                  | {one for one in named if one in modules})


def result_unused(root, entry_points=None, named=()):
    """Modules called in the shipped files with every call's value dropped.

    A module with no call at all is not here: it is reached as a value, and this
    rule is about a call whose answer nobody reads. The order is the shipped
    tree's, so the guard's failure names modules in a stable order.
    """
    modules = shipped_modules(root)
    by_name = {}
    for module, name in modules.items():
        by_name.setdefault(name, []).append(module)
    defs = {path: _defs_of(root, path) for path in modules}
    seen = {}
    for path in scanned_files(root, entry_points, named):
        for module, _function, used in calls_of(path, root, by_name, defs):
            seen.setdefault(module, []).append(used)
    return [module for module in sorted(seen)
            if seen[module] and not any(seen[module])]


def registry_deltas(root):
    """{module: (file, control id, delta)}: the declared deltas, by module.

    A `delta` is a control's statement of what changes when a module runs:
    `{"module": ..., "ab": <case> or "reason": <why no A/B applies>, "text":
    ...}`. An exception to the unused-result rule is this field and nothing
    else: a reason in the registry, named by the control that reaches it.
    """
    out = {}
    folder = Path(root) / "docs" / "controls" / "registry"
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
        try:
            document = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        for control in document.get("controls") or ():
            if not isinstance(control, dict):
                continue
            delta = control.get("delta")
            if not isinstance(delta, dict):
                continue
            module = str(delta.get("module") or "")
            out[module] = (str(path.relative_to(root)).replace("\\", "/"),
                           str(control.get("id") or ""), delta)
    return out


def delta_problems(root, entry_points=None, named=()):
    """What is wrong with the declared deltas: shape, and a stale declaration."""
    modules = shipped_modules(root)
    unused = set(result_unused(root, entry_points=entry_points, named=named))
    problems = []
    for module, (where, control, delta) in sorted(registry_deltas(root).items()):
        name = "%s (%s, %s)" % (module or "<no module>", where, control)
        if module not in modules:
            problems.append("%s: not a shipped module" % (name,))
        text = delta.get("text")
        if not isinstance(text, str) or not text.strip():
            problems.append("%s: delta.text is required" % (name,))
        if ("ab" in delta) == ("reason" in delta):
            problems.append("%s: exactly one of delta.ab and delta.reason"
                            % (name,))
        for key in ("ab", "reason"):
            if key in delta and (not isinstance(delta[key], str)
                                 or not delta[key].strip()):
                problems.append("%s: delta.%s must be a non-empty string"
                                % (name, key))
        if module in modules and module not in unused:
            problems.append("%s: its result is used now, so the delta is stale"
                            % (name,))
    return problems


def refused(root, entry_points=None, named=()):
    """The unused-result modules with no declared delta: what the rule refuses."""
    declared = registry_deltas(root)
    return [module for module in result_unused(root, entry_points=entry_points,
                                               named=named)
            if module not in declared]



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

    def test_a_call_whose_value_is_dropped_is_not_a_use(self):
        """CTL-1[6] R11: called with the answer thrown away changes nothing."""
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "checker.py").write_text(
                "def check():\n    return []\n", encoding="utf-8")
            (root / "entry.py").write_text(
                "import checker\nchecker.check()\n", encoding="utf-8")
            self.assertEqual(result_unused(root, entry_points=("entry.py",)),
                             ["core/checker.py"])
            (root / "entry.py").write_text(
                "import checker\nproblems = checker.check()\n", encoding="utf-8")
            self.assertEqual(result_unused(root, entry_points=("entry.py",)), [],
                             "a consumed value is a use")

    def test_a_name_bound_again_is_not_the_module_it_shares_a_name_with(self):
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "ledger.py").write_text(
                "def append(one):\n    return [one]\n", encoding="utf-8")
            (root / "entry.py").write_text(
                "import ledger\n\n\ndef run():\n    ledger = []\n"
                "    ledger.append(1)\n", encoding="utf-8")
            self.assertEqual(result_unused(root, entry_points=("entry.py",)), [],
                             "a local list is not the module ledger")

    def test_an_imported_function_whose_value_is_dropped_is_not_a_use(self):
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "checker.py").write_text(
                "def check():\n    return []\n", encoding="utf-8")
            (root / "entry.py").write_text(
                "from checker import check\ncheck()\n", encoding="utf-8")
            self.assertEqual(result_unused(root, entry_points=("entry.py",)),
                             ["core/checker.py"])

    def test_a_declared_delta_is_the_exception_and_nothing_else(self):
        """A registry delta naming the module clears it; the shape is checked."""
        with tempfile.TemporaryDirectory(prefix="callers-") as scratch:
            root = Path(scratch)
            (root / "core").mkdir()
            (root / "core" / "checker.py").write_text(
                "def check():\n    return []\n", encoding="utf-8")
            (root / "entry.py").write_text(
                "import checker\nchecker.check()\n", encoding="utf-8")
            self.assertEqual(refused(root, entry_points=("entry.py",)),
                             ["core/checker.py"], "no delta: refused")
            folder = root / "docs" / "controls" / "registry"
            folder.mkdir(parents=True)
            (folder / "entry.json").write_text(json.dumps({
                "schema": "bvh.controls.registry/1", "module": "entry.py",
                "controls": [{"id": "ctl-x", "state": "live",
                              "delta": {"module": "core/checker.py",
                                        "reason": "asserts_into_a_case",
                                        "text": "the check asserts into the "
                                                "caller's case and returns "
                                                "nothing"}}]}), encoding="utf-8")
            self.assertEqual(refused(root, entry_points=("entry.py",)), [],
                             "a named reason clears it")
            malformed = json.loads((folder / "entry.json").read_text(
                encoding="utf-8"))
            malformed["controls"][0]["delta"] = {"module": "core/checker.py"}
            (folder / "entry.json").write_text(json.dumps(malformed),
                                               encoding="utf-8")
            problems = delta_problems(root, entry_points=("entry.py",))
            self.assertEqual(len(problems), 2, problems)
            named = " ".join(problems)
            self.assertIn("delta.text is required", named)
            self.assertIn("exactly one of delta.ab", named)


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

    def test_a_module_reached_with_its_result_unused_declares_its_delta(self):
        """CTL-1[6] R11 on the shipped tree: the measured set and its reasons.

        Measured on this head: one module is called with every call's value
        dropped. A module that joins it is red until it is fixed or a registry
        control declares its delta; a delta whose module uses its result again
        is stale and red too.
        """
        self.assertEqual(result_unused(ROOT, named=NAMED),
                         ["core/contract_suite.py"],
                         "the set of unused-result modules changed: repair the "
                         "call or declare the delta; do not widen the rule")
        self.assertEqual(delta_problems(ROOT, named=NAMED), [])
        self.assertEqual(refused(ROOT, named=NAMED), [])

    def test_the_one_declared_delta_names_its_module_and_its_reason(self):
        module, (where, control, delta) = next(
            iter(sorted(registry_deltas(ROOT).items())))
        self.assertEqual(module, "core/contract_suite.py")
        self.assertEqual(where, "docs/controls/registry/conformance.json")
        self.assertEqual(control, "ctl-conformance-adapter-passes")
        self.assertEqual(delta.get("reason"), "assert_into_case")
        self.assertTrue(delta.get("text"))


if __name__ == "__main__":
    unittest.main()
