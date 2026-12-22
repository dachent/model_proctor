#!/usr/bin/env python3
"""control_registry — every control in one registry, and CI red on an unregistered one.

Lesson #14 (inert controls). CTL-1 answers with one artifact and one direction of
failure, and this module reads it positively — anything it does not recognise is
a refusal:

  * a module **ships a control** by binding `CONTROLS` at module level to a
    literal tuple or list of string literals. Any other binding — an annotation,
    `tuple([...])`, `+`, `+=`, a set, an f-string element, one inside `if` or a
    function, two assignments — is `control_marker_not_literal`, never ignored;
  * a module with a **command-line check** (`__main__` guard that can exit
    non-zero) and no `CONTROLS` is `control_module_unregistered` unless it is
    named in the reviewed exemption list `docs/controls/exempt.json` with a
    reason. The list is allow-only: an entry that no longer matches its module is
    `control_exempt_stale`, so it cannot rot;
  * the registry must list **exactly** the marked controls: a marker with no
    entry is `control_unregistered`, an entry with no marker is
    `control_registry_dangling`, one id declared by two modules is
    `control_marker_duplicate`, a duplicate entry is `control_registry_duplicate`.
    Tolerance is zero in both directions;
  * every entry's **entry point is the shipped one and is its own module**:
    `["python", "{repo}/<module>", ...]`, a tracked file with a `__main__` guard,
    the same path as the entry's `module`, inside the repository. `-c`, `-m`, a
    path under `{tree}`, a sibling directory whose name merely starts with the
    repository path, and a different module are all
    `entry_point_not_shipped` / `entry_point_not_module`;
  * seeds use `args` appended to that command (never their own `argv`), name an
    exact `expect_code`, and a twin exits 0 with inputs that differ from the
    seed's;
  * `docs/controls/inventory.json` is the history: every registered control is in
    it as `live`, every non-live one has a reason, and — when a base commit is
    given — a control in the base registry that is gone now must be `retired` in
    the inventory and is printed by name.

The registry, exemptions and inventory are read through `core/gate_base.py`, so
an empty, missing, unreadable or wrongly shaped one fails with the counts.

Stdlib only, Python 3.10.

CLI:
  python core/control_registry.py --check [--root .] [--base <sha>]
"""
import argparse
import ast
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-1-unregistered-control",
    "ctl-1-control-without-module",
    "ctl-1-entry-shape",
    "ctl-1-marker-not-literal",
    "ctl-1-check-cli-unregistered",
    "ctl-1-entry-point-not-module",
    "ctl-1-twin-not-distinct",
)

SCHEMA = "bvh.controls/1"
REGISTRY_PATH = "docs/controls/registry.json"
EXEMPT_PATH = "docs/controls/exempt.json"
INVENTORY_PATH = "docs/controls/inventory.json"
MARKER = "CONTROLS"
STATES = ("live", "deferred")
ENTRY_FIELDS = ("id", "requirement", "owner_step", "module", "state",
                "entry_point", "seed", "twin", "acceptance_test")
SEED_FIELDS = ("files", "files_bytes", "dirs", "git_init", "args",
               "expect_exit", "expect_code", "expect_text")
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
TEST_PATTERN = re.compile(r"^(?P<path>[^:]+\.py)::(?P<cls>[A-Za-z_][\w.]*)::"
                          r"(?P<method>test_[A-Za-z0-9_]+)$")
SKIP_DIRS = (".git", "__pycache__")


class RegistryRefused(RuntimeError):
    """A registry the harness refuses to read or to accept."""

    def __init__(self, code, detail=None, problems=None):
        self.code = code
        self.detail = detail or ""
        self.problems = tuple(problems or ())
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


@dataclass(frozen=True)
class Entry:
    """One registered control, validated against the tree."""

    data: dict

    @property
    def id(self):
        return self.data["id"]

    @property
    def state(self):
        return self.data["state"]

    @property
    def module(self):
        return self.data["module"]

    @property
    def acceptance_test(self):
        return self.data["acceptance_test"]

    @property
    def entry_point(self):
        return list(self.data["entry_point"])

    @property
    def seed(self):
        return dict(self.data["seed"])

    @property
    def twin(self):
        return dict(self.data["twin"])


def repo_root(root):
    return os.path.abspath(root or os.path.join(_HERE, os.pardir))


def _inside(path, root):
    """True when `path` is inside `root` — a sibling with the same prefix is not."""
    path = os.path.normcase(os.path.abspath(path))
    root = os.path.normcase(os.path.abspath(root)).rstrip(os.sep)
    return path == root or path.startswith(root + os.sep)


def registry_path(root, path=None):
    if path is None:
        return os.path.join(repo_root(root), *REGISTRY_PATH.split("/"))
    return path if os.path.isabs(path) else os.path.join(repo_root(root), path)


def _load_json(root, relative, name, kind="json-object"):
    path = relative if os.path.isabs(relative) else os.path.join(
        repo_root(root), *relative.split("/"))
    return gate_base.read_required(
        [gate_base.Source(name, path, kind=kind)]).value(name)


def _literal_strings(node):
    """The string literals of a tuple/list literal, or None when it is not one."""
    if not isinstance(node, (ast.Tuple, ast.List)):
        return None
    out = []
    for element in node.elts:
        if not (isinstance(element, ast.Constant) and isinstance(element.value, str)):
            return None
        out.append(element.value)
    return out


def _is_main_guard(node):
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    left, right = test.left, test.comparators[0]
    return (isinstance(left, ast.Name) and left.id == "__name__"
            and isinstance(right, ast.Constant) and right.value == "__main__")


def _can_exit_nonzero(body):
    """A guard body that can exit non-zero: sys.exit(<not 0>), raise SystemExit, or a call."""
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Raise) and node.exc is not None:
            return True
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            if name in ("exit", "main", "run", "cli", "check", "refuse", "fail"):
                if name == "exit" and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and first.value == 0:
                        continue
                return True
    return False


def _check_cli_scope(rel):
    """Where a command-line *check* may live: the harness's own tool directories.

    Markers are scanned everywhere; the "a CLI with no marker must be exempt"
    rule is scoped to the directories whose CLIs are harness controls — `core/`,
    `scripts/` and `harnesses/<name>/hooks/`. A test module, a fixture generator,
    an eval arm or a ported package tool is not a control, and pretending it were
    would make the exemption list unreadable.
    """
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if parent in ("core", "scripts"):
        return True
    return parent.startswith("harnesses/") and parent.endswith("/hooks")


def scan_modules(root):
    """Every marker binding, every problem, and every check CLI without markers."""
    root = repo_root(root)
    markers = {}
    problems = []
    check_clis = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if name.endswith(".ps1") or name.endswith(".sh"):
                if not _check_cli_scope(rel):
                    continue
                text = open(path, encoding="utf-8", errors="replace").read()
                if re.search(r"(?m)^\s*exit\s+[1-9]", text):
                    check_clis.append(rel)
                continue
            if not name.endswith(".py"):
                continue
            try:
                with open(path, "rb") as handle:
                    tree = ast.parse(handle.read(), filename=path)
            except (SyntaxError, ValueError) as exc:
                problems.append({"file": rel, "code": "control_marker_unparsable",
                                 "detail": f"{type(exc).__name__}: {exc}"})
                continue
            found = []
            guard = False
            guard_exits = False
            for node in ast.walk(tree):
                if _is_main_guard(node):
                    guard = True
                    guard_exits = guard_exits or _can_exit_nonzero(node.body)
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = (node.targets if isinstance(node, ast.Assign)
                               else [node.target])
                    names = [t.id for t in targets if isinstance(t, ast.Name)]
                    if MARKER not in names:
                        continue
                    top = node in tree.body
                    values = (_literal_strings(node.value)
                              if isinstance(node, ast.Assign) and top else None)
                    if values is None:
                        found.append(None)
                        problems.append({
                            "file": rel, "code": "control_marker_not_literal",
                            "detail": "a %s binding of %s is not a module-level "
                                      "tuple/list literal of strings" % (
                                          "module-level" if top else "nested",
                                          MARKER)})
                    else:
                        for value in values:
                            found.append(value)
                            markers.setdefault(value, []).append(rel)
            if guard and guard_exits and not [id for id in found if id]                     and _check_cli_scope(rel):
                check_clis.append(rel)
    return markers, problems, check_clis


def markers(root):
    """{control id: [file, ...]}, for tests that only need the set."""
    found, _problems, _clis = scan_modules(root)
    return found


def _seed_problems(entry_id, spec, label, require_expectation=True, is_twin=False):
    problems = []
    if not isinstance(spec, dict):
        return [{"id": entry_id, "code": "control_registry_shape",
                 "detail": f"{label} must be an object"}]
    if "argv" in spec:
        # The command is the interpreter plus the registered entry point; a seed
        # that supplies its own argv replaces it, so it is refused by name.
        problems.append({"id": entry_id, "code": "seed_argv_not_allowed",
                         "detail": f"{label}.argv would replace the registered "
                                   f"entry point; use args"})
    unknown = sorted(set(spec) - set(SEED_FIELDS) - {"argv"})
    if unknown:
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label} has unknown field(s) {unknown}"})
    for key in ("files", "files_bytes"):
        if key in spec and not isinstance(spec[key], dict):
            problems.append({"id": entry_id, "code": "control_registry_shape",
                             "detail": f"{label}.{key} must be an object"})
    if "args" in spec and (not isinstance(spec["args"], list)
                           or not all(isinstance(item, str) for item in spec["args"])):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.args must be a list of strings"})
    if "git_init" in spec and not isinstance(spec["git_init"], bool):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.git_init must be true or false"})
    if "dirs" in spec and not isinstance(spec["dirs"], list):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.dirs must be a list"})
    exit_code = spec.get("expect_exit", 0)
    if is_twin:
        if exit_code != 0:
            problems.append({"id": entry_id, "code": "twin_not_clean",
                             "detail": f"{label}.expect_exit is {exit_code!r}; a "
                                       f"clean twin exits 0"})
    else:
        if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code == 0:
            problems.append({"id": entry_id, "code": "control_registry_shape",
                             "detail": f"{label}.expect_exit must be a non-zero integer"})
        if not spec.get("expect_code"):
            problems.append({"id": entry_id, "code": "seed_code_missing",
                             "detail": f"{label} names no exact expect_code"})
    return problems


def entry_point_problem(entry, root):
    """(code, detail) when the entry point is not the shipped one, else None."""
    root = repo_root(root)
    argv = entry.get("entry_point")
    if not isinstance(argv, list) or len(argv) < 2 or not all(
            isinstance(item, str) for item in argv):
        return ("entry_point_not_shipped",
                "entry_point must be a list of at least two strings")
    if os.path.basename(argv[0]) not in ("python", "python3", "python.exe"):
        return ("entry_point_not_shipped",
                f"entry_point must start with python, found {argv[0]!r}")
    if "{tree}" in argv[1] or "{long}" in argv[1]:
        return ("entry_point_not_shipped",
                "the entry point is repository code; a path under the seed's own "
                "tree is not it")
    target = argv[1]
    if target in ("-c", "-m") or target.startswith("-"):
        return ("entry_point_not_shipped",
                f"a seed enters through the shipped CLI, not {target!r} "
                f"(the gate function is not the entry point)")
    resolved = target.replace("{repo}", root)
    if not os.path.isabs(resolved):
        resolved = os.path.join(root, resolved)
    resolved = os.path.normpath(resolved)
    if not _inside(resolved, root):
        return ("entry_point_not_shipped",
                f"{target!r} resolves outside the repository")
    if not os.path.isfile(resolved):
        return ("entry_point_not_shipped", f"{target!r} is not a file")
    module = str(entry.get("module", "")).replace("\\", "/")
    if module and os.path.normpath(os.path.join(root, *module.split("/"))) != resolved:
        return ("entry_point_not_module",
                f"the entry point is {os.path.relpath(resolved, root)!r}, the entry "
                f"declares module {module!r}")
    with open(resolved, encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    if "if __name__ ==" not in text:
        return ("entry_point_not_shipped",
                f"{target!r} has no __main__ guard, so it is not a shipped CLI")
    return None


def acceptance_test_problem(entry, root):
    match = TEST_PATTERN.match(str(entry.get("acceptance_test", "")))
    if not match:
        return ("acceptance_test_missing",
                "acceptance_test must be path::Class::test_method")
    path = os.path.join(repo_root(root), *match.group("path").split("/"))
    if not os.path.isfile(path):
        return ("acceptance_test_missing", f"{match.group('path')} does not exist")
    return None


def _twin_distinct(entry):
    seed, twin = entry.get("seed") or {}, entry.get("twin") or {}
    for key in ("files", "files_bytes", "args"):
        if seed.get(key) != twin.get(key):
            return True
    return False


def validate_entry(entry, root, marked):
    """Every static problem with one entry, as (code, detail[, fatal]) rows."""
    problems = []
    if not isinstance(entry, dict):
        return [("control_registry_shape", "an entry must be an object")]
    missing = [field for field in ENTRY_FIELDS if field not in entry]
    if missing:
        problems.append(("control_registry_shape", f"missing field(s) {missing}"))
        return problems
    entry_id = entry["id"]
    if not isinstance(entry_id, str) or not ID_PATTERN.match(entry_id):
        problems.append(("control_registry_shape",
                         f"id {entry_id!r} is not a stable lowercase slug"))
    if entry["state"] not in STATES:
        problems.append(("control_registry_shape",
                         f"state {entry['state']!r} is not one of {list(STATES)}"))
    module = str(entry["module"]).replace("\\", "/")
    module_path = os.path.join(repo_root(root), *module.split("/"))
    if not os.path.isfile(module_path):
        problems.append(("module_missing", f"{module} does not exist"))
    elif module not in marked.get(entry_id, []):
        # Not fatal on its own: an entry that no module declares is reported as
        # dangling by the set comparison, with one code for one condition.
        problems.append(("marker_not_in_module",
                         f"{module} does not declare {entry_id!r} in its "
                         f"{MARKER} tuple", False))
    problems.extend((row["code"], row["detail"]) for row in
                    _seed_problems(entry_id, entry["seed"], "seed"))
    problems.extend((row["code"], row["detail"]) for row in
                    _seed_problems(entry_id, entry["twin"], "twin", is_twin=True))
    if not _twin_distinct(entry):
        problems.append(("twin_not_distinct",
                         "the seed and the twin carry the same inputs"))
    for problem in (entry_point_problem(entry, root),
                    acceptance_test_problem(entry, root)):
        if problem is not None:
            problems.append((problem[0], problem[1], False))
    return problems


def _load_exempt(root):
    document = _load_json(root, EXEMPT_PATH, "exempt")
    if document.get("schema") != "bvh.control-exempt/1":
        raise RegistryRefused("control_exempt_shape",
                              f"exempt schema must be bvh.control-exempt/1")
    modules = document.get("modules")
    if not isinstance(modules, list):
        raise RegistryRefused("control_exempt_shape", "modules must be an array")
    out = {}
    for row in modules:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str) \
                or not isinstance(row.get("reason"), str) or not row["reason"]:
            raise RegistryRefused("control_exempt_shape",
                                  f"{row!r} needs a path and a reason")
        out[row["path"].replace("\\", "/")] = row["reason"]
    return out


def _load_inventory(root):
    document = _load_json(root, INVENTORY_PATH, "inventory")
    if document.get("schema") != "bvh.control-inventory/1":
        raise RegistryRefused("control_inventory_shape",
                              "inventory schema must be bvh.control-inventory/1")
    rows = document.get("controls")
    if not isinstance(rows, list) or not rows:
        raise RegistryRefused("control_inventory_shape",
                              "controls must be a non-empty array")
    out = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise RegistryRefused("control_inventory_shape", f"{row!r} names no id")
        state = row.get("state")
        if state not in ("live", "deferred", "retired"):
            raise RegistryRefused("control_inventory_shape",
                                  f"{row['id']!r} has state {state!r}")
        if state != "live" and not row.get("reason"):
            raise RegistryRefused("control_inventory_shape",
                                  f"{row['id']!r} is {state} without a reason")
        out[row["id"]] = dict(row)
    return out


def load(root, path=None, strict=True):
    """Every entry plus notes, validated statically against the tree."""
    resolved = registry_path(root, path)
    root = repo_root(root)
    document = _load_json(root, resolved, "registry")
    if document.get("schema") != SCHEMA:
        raise RegistryRefused("control_registry_shape",
                              f"schema must be {SCHEMA!r}, found "
                              f"{document.get('schema')!r}")
    raw = document.get("controls")
    if not isinstance(raw, list) or not raw:
        raise RegistryRefused("control_registry_shape",
                              "controls must be a non-empty array")
    marked, scan_problems, _clis = scan_modules(root)
    entries = []
    problems = list(scan_problems)
    notes = []
    seen = set()
    duplicates = []
    for item in raw:
        if isinstance(item, dict):
            entries.append(Entry(item))
            if item.get("id") in seen:
                duplicates.append(item["id"])
                problems.append({"id": item["id"],
                                 "code": "control_registry_duplicate",
                                 "detail": "two entries share this id"})
            seen.add(item.get("id"))
        for row in validate_entry(item, root, marked):
            code, detail = row[0], row[1]
            fatal = row[2] if len(row) > 2 else True
            target = problems if (fatal or strict) else notes
            target.append({"id": (item or {}).get("id"), "code": code,
                           "detail": detail})
    for control, files in sorted(marked.items()):
        if len(set(files)) > 1:
            problems.append({"id": control, "code": "control_marker_duplicate",
                             "detail": f"declared by {sorted(set(files))}"})
    if problems:
        code = "control_registry_duplicate" if duplicates else "control_registry_shape"
        raise RegistryRefused(code, f"{len(problems)} problem(s) in {resolved}",
                              problems=problems)
    return tuple(entries), notes


def _base_ids(root, base):
    """The control ids of the merge base's registry, read from git."""
    if not base:
        return None
    verify = None
    try:
        verify = subprocess.run(
            ["git", "-C", repo_root(root), "rev-parse", "--verify", "--quiet",
             base + "^{commit}"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RegistryRefused("base_unreadable", f"{type(exc).__name__}: {exc}")
    if verify.returncode != 0:
        raise RegistryRefused("base_unreadable",
                              f"{base!r} is not a commit in this repository")
    try:
        run = subprocess.run(
            ["git", "-C", repo_root(root), "show",
             f"{base}:{REGISTRY_PATH}"],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RegistryRefused("base_unreadable", f"{type(exc).__name__}: {exc}")
    if run.returncode != 0:
        detail = (run.stderr or run.stdout).strip()
        # The base is a real commit (verified above); if it has no registry file,
        # no control existed then, so there is nothing to retire.
        if "does not exist" in detail or "exists on disk" in detail:
            return set()
        raise RegistryRefused("base_unreadable", detail[-300:])
    try:
        document = json.loads(run.stdout)
    except ValueError as exc:
        raise RegistryRefused("base_unreadable", f"{REGISTRY_PATH} at base: {exc}")
    return {row["id"] for row in document.get("controls", [])
            if isinstance(row, dict) and isinstance(row.get("id"), str)}


def check(root=None, path=None, base=None):
    """The CI answer: set equality, the shape, the exemptions and the inventory."""
    root = repo_root(root)
    resolved = registry_path(root, path)
    marked, scan_problems, check_clis = scan_modules(root)
    report = {"ok": False, "root": root, "registry": resolved,
              "problems": list(scan_problems), "retired": [], "base": base}
    try:
        entries, notes = load(root, path, strict=False)
        exempt = _load_exempt(root)
        inventory = _load_inventory(root)
    except gate_base.InputRefused as exc:
        # An absent or unreadable exempt/inventory file is a refusal with its
        # code, never a traceback out of the CLI.
        report.update(code=exc.code, detail=str(exc), counts=exc.counts)
        return report
    except RegistryRefused as exc:
        problems = report["problems"] + list(exc.problems)
        # The specific refusal is the answer; the shape code is only the wrapper.
        first = problems[0]["code"] if problems else exc.code
        report.update(code=first if first else exc.code,
                      detail=exc.detail, problems=problems)
        return report
    report["problems"].extend(notes)
    registered = {entry.id for entry in entries}
    registered_state = {entry.id: entry.state for entry in entries}
    unregistered = sorted(set(marked) - registered)
    dangling = sorted(registered - set(marked))
    report.update(
        registered=len(registered), found=len(marked),
        live=sum(1 for entry in entries if entry.state == "live"),
        deferred=sum(1 for entry in entries if entry.state == "deferred"),
        unregistered=[{"id": control, "files": sorted(set(marked[control]))}
                      for control in unregistered],
        unregistered_count=len(unregistered),
        dangling=dangling, dangling_count=len(dangling))

    # A check CLI with no markers must be a reviewed exemption.
    unexempted = [rel for rel in check_clis if rel not in exempt]
    if unexempted:
        report["problems"].append({"code": "control_module_unregistered",
                                   "detail": sorted(unexempted)})
    stale = sorted(set(exempt) - set(check_clis))
    if stale:
        report["problems"].append({"code": "control_exempt_stale",
                                   "detail": stale})

    # The inventory is the history; nothing may vanish from it silently.
    missing_inventory = sorted(registered - set(inventory))
    if missing_inventory:
        report["problems"].append({"code": "control_inventory_missing",
                                   "detail": missing_inventory})
    for control in sorted(registered):
        row = inventory.get(control)
        if row is not None and row["state"] != "live":
            report["problems"].append({"code": "control_inventory_state",
                                       "id": control,
                                       "detail": f"the inventory says "
                                                 f"{row['state']!r} but the "
                                                 f"registry lists it live"})
    for control, row in sorted(inventory.items()):
        if row["state"] == "retired":
            report["retired"].append({"id": control, "reason": row.get("reason")})
    try:
        base_ids = _base_ids(root, base)
    except RegistryRefused as exc:
        report.update(code=exc.code, detail=exc.detail)
        return report
    if base_ids is not None:
        gone = sorted(base_ids - registered)
        for control in gone:
            row = inventory.get(control)
            if row is None or row["state"] != "retired":
                report["problems"].append({
                    "code": "control_retired_unrecorded", "id": control,
                    "detail": f"{control} was in the base registry and is gone; "
                              f"record it as retired with a reason"})

    if unregistered:
        report["code"] = "control_unregistered"
        report["detail"] = ("a module declares a control the registry does not "
                            "list: " + ", ".join(unregistered))
    elif dangling:
        report["code"] = "control_registry_dangling"
        report["detail"] = ("the registry lists a control no module declares: "
                            + ", ".join(dangling))
    elif report["problems"]:
        report["code"] = report["problems"][0]["code"]
        report["detail"] = report["problems"][0].get("detail", "")
    else:
        report["ok"] = True
        report["code"] = None
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the control registry.")
    parser.add_argument("--check", action="store_true", required=True)
    parser.add_argument("--root", default=None)
    parser.add_argument("--registry", default=None)
    parser.add_argument("--base", default=os.environ.get("BVH_BASE_SHA") or None,
                        help="the merge base commit (default: $BVH_BASE_SHA); a "
                             "control that left the registry must be retired with "
                             "a reason")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    report = check(root=args.root, path=args.registry, base=args.base)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
