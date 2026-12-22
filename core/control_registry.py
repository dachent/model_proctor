#!/usr/bin/env python3
"""control_registry — every control in one registry, and CI red on an unregistered one.

Lesson #14 (inert controls): 133 controls of the source project could not stop
anything, and the four largest classes were "pass by construction", "prose with
no enforcer", "never wired" and "fail open". CTL-1 answers with one artifact and
one direction of failure:

  * a module that **ships a control** declares it in a module-level `CONTROLS`
    tuple — that tuple is the marker the scan reads (AST, never a regex over a
    comment);
  * the registry `docs/controls/registry.json` must list **exactly** the marked
    controls: a marker with no entry is `control_unregistered` (CI red), an entry
    with no marker is `control_registry_dangling` (CI red), and a duplicate id is
    refused. Tolerance is zero in both directions, so a renamed, added, edited or
    deleted control changes the answer in one of the two lists;
  * every entry's **entry point is the shipped one**: `["python", "{repo}/<file>.py",
    ...]` naming a tracked file with a `main(` and a `__main__` guard. A seed that
    calls the gate function, an import (`-c`) or a module (`-m`) is
    `entry_point_not_shipped`, and `core/seed_runner.py` refuses to run it;
  * every entry names its **acceptance test** (`path::Class::method`); the test
    that proves the control exists is the seed (plan R10), so a missing test file
    is red here before the runner ever executes it.

The registry is read through `core/gate_base.py`, so an empty, missing,
unreadable or wrongly shaped registry fails with the counts instead of reading
as "no controls".

Stdlib only, Python 3.10.

CLI:
  python core/control_registry.py --check [--root .] [--registry docs/controls/registry.json]
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-1-unregistered-control",
    "ctl-1-control-without-module",
    "ctl-1-entry-shape",
)

import argparse
import ast
import json
import os
import re
import sys
from dataclasses import dataclass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402

SCHEMA = "bvh.controls/1"
REGISTRY_PATH = "docs/controls/registry.json"
MARKER = "CONTROLS"
STATES = ("live", "deferred")
ENTRY_FIELDS = ("id", "requirement", "owner_step", "module", "state",
                "entry_point", "seed", "twin", "acceptance_test")
SEED_FIELDS = ("files", "files_bytes", "dirs", "git_init", "argv",
               "expect_exit", "expect_code", "expect_text")
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
TEST_PATTERN = re.compile(r"^(?P<path>[^:]+\.py)::(?P<cls>[A-Za-z_][\w.]*)::"
                          r"(?P<method>test_[A-Za-z0-9_]+)$")
SKIP_DIRS = (".git", "__pycache__", "node_modules", "venv", ".venv")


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


def _repo_root(root):
    return os.path.abspath(root or os.path.join(_HERE, os.pardir))


def registry_path(root, path=None):
    if path is None:
        return os.path.join(_repo_root(root), *REGISTRY_PATH.split("/"))
    return path if os.path.isabs(path) else os.path.join(_repo_root(root), path)


def markers(root):
    """{control id: [file, ...]} from every module-level CONTROLS tuple."""
    found = {}
    problems = []
    root = _repo_root(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            try:
                with open(path, "rb") as handle:
                    tree = ast.parse(handle.read(), filename=path)
            except (SyntaxError, ValueError) as exc:
                problems.append({"file": rel, "code": "control_marker_unparsable",
                                 "detail": f"{type(exc).__name__}: {exc}"})
                continue
            for node in tree.body:
                if not isinstance(node, ast.Assign):
                    continue
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if MARKER not in targets:
                    continue
                values = node.value.elts if isinstance(node.value, (ast.Tuple, ast.List)) else []
                for element in values:
                    if isinstance(element, ast.Constant) and isinstance(element.value, str):
                        found.setdefault(element.value, []).append(rel)
    return found, problems


def _seed_problems(entry_id, spec, label, require_expectation=True):
    problems = []
    if not isinstance(spec, dict):
        return [{"id": entry_id, "code": "control_registry_shape",
                 "detail": f"{label} must be an object"}]
    unknown = sorted(set(spec) - set(SEED_FIELDS))
    if unknown:
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label} has unknown field(s) {unknown}"})
    if "argv" in spec and (not isinstance(spec["argv"], list)
                           or not all(isinstance(item, str) for item in spec["argv"])):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.argv must be a list of strings"})
    for key in ("files", "files_bytes"):
        if key in spec and not isinstance(spec[key], dict):
            problems.append({"id": entry_id, "code": "control_registry_shape",
                             "detail": f"{label}.{key} must be an object"})
    if "git_init" in spec and not isinstance(spec["git_init"], bool):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.git_init must be true or false"})
    if "dirs" in spec and not isinstance(spec["dirs"], list):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.dirs must be a list"})
    exit_code = spec.get("expect_exit")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.expect_exit must be an integer"})
    if require_expectation and not spec.get("expect_code") and not spec.get("expect_text"):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label} names no expect_code or expect_text"})
    return problems


def entry_point_problem(entry, root):
    """(code, detail) when the entry point is not the shipped one, else None."""
    argv = entry.get("entry_point")
    if not isinstance(argv, list) or len(argv) < 2 or not all(
            isinstance(item, str) for item in argv):
        return ("entry_point_not_shipped",
                "entry_point must be a list of at least two strings")
    if os.path.basename(argv[0]) not in ("python", "python3", "python.exe"):
        return ("entry_point_not_shipped",
                f"entry_point must start with python, found {argv[0]!r}")
    target = argv[1]
    if target in ("-c", "-m") or target.startswith("-"):
        return ("entry_point_not_shipped",
                f"a seed enters through the shipped CLI, not {target!r} "
                f"(the gate function is not the entry point)")
    resolved = target.replace("{repo}", _repo_root(root)).replace("{tree}", ".")
    resolved = resolved.replace("{long}", ".")
    if not os.path.isabs(resolved):
        resolved = os.path.join(_repo_root(root), resolved)
    resolved = os.path.normpath(resolved)
    if not resolved.startswith(_repo_root(root)):
        return ("entry_point_not_shipped",
                f"{target!r} resolves outside the repository")
    if not os.path.isfile(resolved):
        return ("entry_point_not_shipped", f"{target!r} is not a file")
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
    path = os.path.join(_repo_root(root), *match.group("path").split("/"))
    if not os.path.isfile(path):
        return ("acceptance_test_missing", f"{match.group('path')} does not exist")
    return None


def validate_entry(entry, root, marked):
    """Every static problem with one entry, as (code, detail) rows."""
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
    module_path = os.path.join(_repo_root(root), *module.split("/"))
    if not os.path.isfile(module_path):
        problems.append(("module_missing", f"{module} does not exist"))
    elif module not in marked.get(entry_id, []):
        # Not fatal on its own: an entry that no module declares is reported as
        # dangling by the set comparison, with one code for one condition.
        problems.append(("marker_not_in_module",
                         f"{module} does not declare {entry_id!r} in its "
                         f"{MARKER} tuple", False))
    problems.extend(_seed_problems(entry_id, entry["seed"], "seed"))
    problems.extend(_seed_problems(entry_id, entry["twin"], "twin",
                                   require_expectation=False))
    for problem in (entry_point_problem(entry, root),
                    acceptance_test_problem(entry, root)):
        if problem is not None:
            # Not fatal here either: the seed runner names the control with this
            # code as "not live", and `check()` still turns red.
            problems.append((problem[0], problem[1], False))
    return problems


def load(root, path=None, strict=False):
    """Every entry, validated statically; raises RegistryRefused with counts.

    `strict=False` keeps the non-fatal notes (a module that does not declare an
    id the registry lists) for `check()`, which reports them only when the set
    comparison found nothing to say first.
    """
    resolved = registry_path(root, path)
    source = gate_base.Source("registry", resolved, kind="json-object")
    document = gate_base.read_required([source]).value("registry")
    if document.get("schema") != SCHEMA:
        raise RegistryRefused("control_registry_shape",
                              f"schema must be {SCHEMA!r}, found "
                              f"{document.get('schema')!r}")
    raw = document.get("controls")
    if not isinstance(raw, list) or not raw:
        raise RegistryRefused("control_registry_shape",
                              "controls must be a non-empty array")
    marked, scan_problems = markers(root)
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
    if problems:
        code = "control_registry_duplicate" if duplicates else "control_registry_shape"
        raise RegistryRefused(code, f"{len(problems)} problem(s) in {resolved}",
                              problems=problems)
    return tuple(entries), notes


def check(root=None, path=None):
    """The CI answer: set equality between markers and registry, plus shape."""
    root = _repo_root(root)
    resolved = registry_path(root, path)
    marked, scan_problems = markers(root)
    report = {"ok": False, "root": root, "registry": resolved,
              "problems": list(scan_problems)}
    try:
        entries, notes = load(root, path, strict=False)
    except RegistryRefused as exc:
        report.update(code=exc.code, detail=exc.detail,
                      problems=report["problems"] + list(exc.problems))
        return report
    report["problems"].extend(notes)
    registered = {entry.id for entry in entries}
    unregistered = sorted(set(marked) - registered)
    dangling = sorted(registered - set(marked))
    report.update(
        registered=len(registered), found=len(marked),
        live=sum(1 for entry in entries if entry.state == "live"),
        deferred=sum(1 for entry in entries if entry.state == "deferred"),
        unregistered=[{"id": control, "files": sorted(marked[control])}
                      for control in unregistered],
        unregistered_count=len(unregistered),
        dangling=dangling, dangling_count=len(dangling))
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
        report["detail"] = report["problems"][0]["detail"]
    else:
        report["ok"] = True
        report["code"] = None
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the control registry.")
    parser.add_argument("--check", action="store_true", required=True)
    parser.add_argument("--root", default=None)
    parser.add_argument("--registry", default=None)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    report = check(root=args.root, path=args.registry)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
