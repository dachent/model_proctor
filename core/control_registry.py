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
  * the files are **one per module** — `docs/controls/registry/<module>.json` and
    `docs/controls/exempt/<module>.json` — so two packages that add a control or an
    exemption touch different files and never conflict. Each registry file names
    its module and holds only that module's controls;
  * the **base** is required: a control that was live at the base and is gone now
    must be recorded in `docs/controls/retired.json` with a reason, a control that
    is now `deferred` must carry its own `defer_reason`, and a run without a base
    is `base_missing` unless it says `--local` (the report then says `base: local`).
    A base that is not a commit is `base_unreadable`.
  * a **blocking gate must be calibrated** (CTL-6). The calibration record
    `docs/controls/calibration.json` is read here through
    `core/gate_calibration.py`: a record that is empty, unreadable or fails one
    of its own rules is this check's problem with that code, and a record
    deleted from a tree whose base carried it is `records_none`. A tree that
    ships no record, and had none at its base, carries no gate this check could
    calibrate and is silent.
  * a control may carry a **`delta`** (CTL-1[6], R11): what changes when the
    module runs — `{"module": ..., "ab": <case> | "reason": <why no A/B
    applies>, "text": ...}`. The shipped-callers guard refuses a module whose
    every caller throws its answer away unless a delta names it; the field is
    read by that guard, and this check requires nothing of it.

The files are read through `core/gate_base.py`, so an empty, missing, unreadable
or wrongly shaped one fails with the counts.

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
import gate_calibration  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-1-unregistered-control",
    "ctl-1-control-without-module",
    "ctl-1-entry-shape",
    "ctl-1-marker-not-literal",
    "ctl-1-check-cli-unregistered",
    "ctl-1-entry-point-not-module",
    "ctl-1-twin-not-distinct",
    "ctl-1-pending-shape",
    "ctl-6-calibration-input-missing",
)

SCHEMA = "bvh.controls.registry/1"
EXEMPT_SCHEMA = "bvh.controls.exempt/1"
RETIRED_SCHEMA = "bvh.controls.retired/1"
REGISTRY_DIR = "docs/controls/registry"
EXEMPT_DIR = "docs/controls/exempt"
RETIRED_PATH = "docs/controls/retired.json"
CALIBRATION_PATH = "docs/controls/calibration.json"
MARKER = "CONTROLS"
STATES = ("live", "deferred")
ENTRY_FIELDS = ("id", "requirement", "owner_step", "module", "state",
                "entry_point", "seed", "twin", "acceptance_test")
SEED_FIELDS = ("files", "files_bytes", "files_from", "files_from_digest",
               "dirs", "git_init", "args", "paths", "expect_exit",
               "expect_code", "expect_text", "measured")
#: The one thing the plant step can measure, and write into the seed's tree
#: (r49): a versions lock naming what this machine states, so a clean twin of a
#: command that measures needs no reading typed by hand. Nothing else is offered.
MEASURED_KINDS = ("observed_lock",)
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
        return os.path.join(repo_root(root), *REGISTRY_DIR.split("/"))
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
                with open(path, encoding="utf-8", errors="replace") as handle:
                    text = handle.read()
                # A shell check may end `exit 1`/`exit 2`, `exit $fail` or
                # `exit "$fail"`: the status is still a refusal, and the
                # scan must see it.
                if re.search(r'(?m)^\s*exit\s+(?:[1-9]|["\']?\$)', text):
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


def lf_bytes(data):
    """A file's bytes with CRLF made LF — the one spelling a digest is over.

    git checks a file out with the line endings the workstation asks for, so
    the same blob is CRLF here and LF on a runner; the writer and the checker
    both use this, and a hook written from it runs on Linux too (49).
    """
    return data.replace(b"\r\n", b"\n")


def source_digest(data):
    """The sha256 a row's `files_from_digest` must hold for these bytes."""
    import hashlib
    return hashlib.sha256(lf_bytes(data)).hexdigest()


def _files_from_problems(entry_id, spec, label, root, name, source):
    """47: a file a seed names is repository-relative, tracked, and pinned.

    A seed cannot spell a repository file's bytes twice, so `files_from` names
    one; the name is refused by code if it is absolute, carries a drive, a
    backslash or a `..`, names no file, or names one the repository does not
    track. `files_from_digest` must hold the sha256 of the bytes the name
    resolves to — else a changed file would leave a checked row standing.
    """
    import hashlib
    rows = []
    text = source if isinstance(source, str) else ""

    def refuse(code, detail):
        rows.append({"id": entry_id, "code": code,
                     "detail": f"{label}.files_from[{name!r}] {detail}"})

    if not text:
        refuse("files_from_path", "must be a string naming a repository file")
        return rows
    if "\\" in text:
        refuse("files_from_path", "must use forward slashes, not a backslash")
        return rows
    if text.startswith("/") or ":" in text.split("/")[0]:
        refuse("files_from_path", "must be relative to the repository root")
        return rows
    if ".." in text.split("/"):
        refuse("files_from_path", "must not climb out of the repository")
        return rows
    if root is None:
        refuse("files_from_no_root",
               "the registry was checked without a repository root")
        return rows
    path = os.path.join(repo_root(root), *text.split("/"))
    if not os.path.isfile(path):
        refuse("files_from_missing", f"{text} is not a file in this repository")
        return rows
    tracked = subprocess.run(
        ["git", "-C", repo_root(root), "ls-files", "--error-unmatch", "--", text],
        capture_output=True, text=True)
    if tracked.returncode != 0:
        refuse("files_from_untracked", f"{text} is not tracked by git")
    recorded = (spec.get("files_from_digest") or {}).get(text)
    with open(path, "rb") as handle:
        actual = source_digest(handle.read())
    if recorded != actual:
        refuse("files_from_changed",
               f"{text} is {actual}, the row names {recorded!r}")
    return rows


def _seed_problems(entry_id, spec, label, root=None, require_expectation=True,
                  is_twin=False):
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
    for key in ("files", "files_bytes", "files_from"):
        if key in spec and not isinstance(spec[key], dict):
            problems.append({"id": entry_id, "code": "control_registry_shape",
                             "detail": f"{label}.{key} must be an object"})
    for name, source in (spec.get("files_from") or {}).items():
        problems.extend(_files_from_problems(entry_id, spec, label, root,
                                             name, source))
    if "measured" in spec:
        rows = spec["measured"]
        if not isinstance(rows, dict) or not rows or not all(
                isinstance(key, str) and key and "/" not in key
                and "\\" not in key and isinstance(value, str)
                and value in MEASURED_KINDS
                for key, value in rows.items()):
            problems.append({"id": entry_id, "code": "control_registry_shape",
                             "detail": f"{label}.measured maps a file name to "
                                       f"one of {list(MEASURED_KINDS)}"})
        # a file the measured step names may also be seeded by `files`: the plant
        # step replaces its `components` and keeps every other key (a lock's pins
        # table, r49); no other key may write the name
        from_files = set(spec.get("files_from") or ())
        both = sorted(set(rows or ()) & from_files)
        if both:
            problems.append({"id": entry_id, "code": "control_registry_shape",
                             "detail": f"{label}.measured writes {both}, which "
                                       f"another key already writes"})
    if "args" in spec and (not isinstance(spec["args"], list)
                           or not all(isinstance(item, str) for item in spec["args"])):
        problems.append({"id": entry_id, "code": "control_registry_shape",
                         "detail": f"{label}.args must be a list of strings"})
    if "paths" in spec:
        # a root of core/paths.py moved into the seed's own tree, so a seed never
        # reads what the workstation has installed; nothing else of the
        # environment can be set, and nothing outside the tree can be named
        rows = spec["paths"]
        if not isinstance(rows, dict) or not all(
                re.fullmatch(r"[a-z_]+", str(key)) and isinstance(value, str)
                and re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*", value)
                for key, value in rows.items()):
            problems.append({"id": entry_id, "code": "control_registry_shape",
                             "detail": f"{label}.paths must map a root's name to a "
                                       f"folder inside the seed tree"})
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
                    _seed_problems(entry_id, entry["seed"], "seed", root))
    problems.extend((row["code"], row["detail"]) for row in
                    _seed_problems(entry_id, entry["twin"], "twin", root,
                                   is_twin=True))
    if not _twin_distinct(entry):
        problems.append(("twin_not_distinct",
                         "the seed and the twin carry the same inputs"))
    for problem in (entry_point_problem(entry, root),
                    acceptance_test_problem(entry, root)):
        if problem is not None:
            problems.append((problem[0], problem[1], False))
    return problems


def _load_exempt(root):
    directory = os.path.join(repo_root(root), *EXEMPT_DIR.split("/"))
    if not os.path.isdir(directory):
        raise RegistryRefused("control_exempt_shape",
                              f"{EXEMPT_DIR} does not exist")
    out = {}
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        document = _load_json(directory, path, "exempt")
        if document.get("schema") != EXEMPT_SCHEMA:
            raise RegistryRefused("control_exempt_shape",
                                  f"{name}: schema must be {EXEMPT_SCHEMA!r}")
        module = document.get("module")
        reason = document.get("reason")
        if not isinstance(module, str) or not module or not isinstance(reason, str)                 or not reason:
            raise RegistryRefused("control_exempt_shape",
                                  f"{name} needs a module and a reason")
        out[module.replace("\\", "/")] = reason
    return out


def _load_retired(root):
    """Ids that left the registry since the base, each with its reason."""
    document = _load_json(root, RETIRED_PATH, "retired")
    if document.get("schema") != RETIRED_SCHEMA:
        raise RegistryRefused("control_retired_shape",
                              f"retired schema must be {RETIRED_SCHEMA!r}")
    rows = document.get("controls") or []
    if not isinstance(rows, list):
        raise RegistryRefused("control_retired_shape", "controls must be an array")
    out = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str)                 or not isinstance(row.get("reason"), str) or not row["reason"]:
            raise RegistryRefused("control_retired_shape",
                                  f"{row!r} needs an id and a reason")
        out[row["id"]] = row["reason"]
    return out


def _tracked_at_base(root, base, relative):
    """True when `base` carries the file, False when it does not, None unreadable.

    `None` never refuses by itself: an unreadable base is already a refusal of
    the run (`_base_ids`), and a tree that is not a git repository (a fixture)
    has no base to ask.
    """
    if not base:
        return None
    try:
        listing = subprocess.run(
            ["git", "-C", root, "ls-tree", "-r", "--name-only", base, "--",
             relative], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listing.returncode != 0:
        return None
    return bool((listing.stdout or "").strip())


def _calibration_problems(root, base):
    """CTL-6: a blocking gate that is not calibrated refuses this check.

    The record is `docs/controls/calibration.json`, the array
    `core/gate_calibration.py` reads. A tree that carries no record and had none
    at its base is silent: a repository that ships no calibration ships no gate
    this check can calibrate. A record deleted from a base that had one is
    `records_none` (forgetting a calibration is a refusal), and a record that is
    present is read and judged in full, so an empty, unreadable or uncalibrated
    one is the problem's own code from `gate_calibration`, never a green.
    """
    resolved = repo_root(root)
    path = os.path.join(resolved, *CALIBRATION_PATH.split("/"))
    if not os.path.isfile(path):
        if _tracked_at_base(resolved, base, CALIBRATION_PATH):
            return [{"code": "records_none",
                     "detail": f"{CALIBRATION_PATH} is gone from a tree whose base "
                               f"carried it; an empty calibration file proves "
                               f"nothing"}]
        return []
    try:
        records = gate_calibration.load(path, base_dir=resolved)
        verdict = gate_calibration.evaluate_all(records, base_dir=resolved)
    except gate_calibration.GateRefused as exc:
        return [{"code": exc.code,
                 "detail": f"{CALIBRATION_PATH}: {exc.detail or exc.code}"}]
    except gate_base.InputRefused as exc:
        return [{"code": getattr(exc, "code", "records_none"),
                 "detail": f"{CALIBRATION_PATH} cannot be read: {exc}"}]
    if verdict["ok"]:
        return []
    bad = [one for one in verdict["verdicts"]
           if one["blocking"] and not one["calibrated"]]
    detail = "; ".join(f"{one['gate']}: {one['detail']}" for one in bad) \
        or verdict["detail"]
    return [{"code": verdict["code"],
             "detail": f"a blocking gate is not calibrated "
                       f"({verdict['calibrated']} of {verdict['blocking']} "
                       f"blocking): {detail}"}]


def _registry_files(root):
    directory = os.path.join(repo_root(root), *REGISTRY_DIR.split("/"))
    if not os.path.isdir(directory):
        raise RegistryRefused("registry_dir_missing",
                              f"{REGISTRY_DIR} does not exist; a control is a file "
                              f"per module")
    files = sorted(name for name in os.listdir(directory) if name.endswith(".json"))
    if not files:
        raise RegistryRefused("registry_dir_missing",
                              f"{REGISTRY_DIR} holds no registry file")
    return [os.path.join(directory, name) for name in files]


def load(root, path=None, strict=True):
    """Every entry from every per-module file, validated against the tree."""
    root = repo_root(root)
    if path is not None:
        files = [path if os.path.isabs(path) else os.path.join(root, path)]
    else:
        files = _registry_files(root)
    marked, scan_problems, _clis = scan_modules(root)
    entries = []
    problems = list(scan_problems)
    notes = []
    seen = set()
    duplicates = []
    for name in files:
        document = _load_json(os.path.dirname(name) or root, name, "registry")
        if document.get("schema") != SCHEMA:
            raise RegistryRefused("control_registry_shape",
                                  f"{name}: schema must be {SCHEMA!r}")
        module = str(document.get("module", "")).replace("\\", "/")
        raw = document.get("controls")
        if not isinstance(raw, list) or not raw:
            raise RegistryRefused("control_registry_shape",
                                  f"{name}: controls must be a non-empty array")
        for item in raw:
            if not isinstance(item, dict):
                problems.append({"id": None, "code": "control_registry_shape",
                                 "detail": f"{name}: an entry must be an object"})
                continue
            if not isinstance(item.get("id"), str) or not item["id"]:
                # Never hashed or formatted raw: a list id would be a traceback.
                problems.append({"id": None, "code": "control_registry_shape",
                                 "detail": f"{name}: an entry names no id"})
                continue
            if module and                     str(item.get("module", "")).replace("\\", "/") != module:
                problems.append({"id": item["id"],
                                 "code": "control_registry_shape",
                                 "detail": f"{name} is the file of {module!r} but "
                                           f"holds {item.get('module')!r}"})
            entries.append(Entry(item))
            if item["id"] in seen:
                duplicates.append(item["id"])
                problems.append({"id": item["id"],
                                 "code": "control_registry_duplicate",
                                 "detail": "two entries share this id"})
            seen.add(item["id"])
            for row in validate_entry(item, root, marked):
                code, detail = row[0], row[1]
                fatal = row[2] if len(row) > 2 else True
                target = problems if (fatal or strict) else notes
                target.append({"id": (item or {}).get("id"), "code": code,
                               "detail": detail})
    for control, locations in sorted(marked.items()):
        if len(set(locations)) > 1:
            problems.append({"id": control, "code": "control_marker_duplicate",
                             "detail": f"declared by {sorted(set(locations))}"})
    if problems:
        code = "control_registry_duplicate" if duplicates else "control_registry_shape"
        raise RegistryRefused(code, f"{len(problems)} problem(s) in {REGISTRY_DIR}",
                              problems=problems)
    return tuple(entries), notes


def _base_ids(root, base, report=None):
    """The control ids in the base's registry files, read from git."""
    if not base:
        return None
    root = repo_root(root)
    try:
        # `rev-parse --verify` accepts a full sha that is not in the history (a
        # shallow clone); `cat-file -e` asks whether the object is really here.
        verify = subprocess.run(
            ["git", "-C", root, "cat-file", "-e", base + "^{commit}"],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RegistryRefused("base_unreadable", f"{type(exc).__name__}: {exc}")
    if verify.returncode != 0:
        raise RegistryRefused("base_unreadable",
                              f"{base!r} is not a commit in this repository")
    listing = subprocess.run(
        ["git", "-C", root, "ls-tree", "-r", "--name-only", base, "--",
         REGISTRY_DIR], capture_output=True, text=True, timeout=120)
    if listing.returncode != 0:
        detail = (listing.stderr or listing.stdout).strip()
        if "does not exist" in detail or "exists on disk" in detail:
            if report is not None:
                report["base_has_registry"] = False
            return set()
        raise RegistryRefused("base_unreadable", detail[-300:])
    if report is not None:
        report["base_has_registry"] = bool(
            [line for line in (listing.stdout or "").splitlines() if line.strip()])
    ids = set()
    for name in [line.strip() for line in (listing.stdout or "").splitlines()
                 if line.strip().endswith(".json")]:
        run = subprocess.run(["git", "-C", root, "show", f"{base}:{name}"],
                             capture_output=True, text=True, timeout=120)
        if run.returncode != 0:
            raise RegistryRefused("base_unreadable",
                                  (run.stderr or run.stdout).strip()[-300:])
        try:
            document = json.loads(run.stdout)
        except ValueError as exc:
            raise RegistryRefused("base_unreadable", f"{name} at base: {exc}")
        for row in document.get("controls", []):
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            ids.add(row["id"])
            if report is not None:
                report.setdefault("base_states", {})[row["id"]] = row.get(
                    "state", "live")
    return ids


ZERO_SHA = "0" * 40
DEFER_REASON_MIN = 20
MERGE_KEYS = ("BVH_BASE_SHA", "BVH_BASE_SHA_PUSH")
PENDING_SCHEMA = "bvh.controls.pending/1"
PENDING_PATH = "docs/controls/pending.json"
PENDING_FIELDS = ("id", "requirement", "module", "owner_step",
                  "acceptance_test", "codes", "reason")
# The steps the plan has (4.3). A pending control names the one that ships the
# command, hook or governor path through which it refuses.
STEP_LIST = ("S0", "S1a", "S1b", "S2", "S2-IF", "S3", "S4", "S5", "S6",
             "S7a", "S7b", "S8", "S9", "S10", "S11-inc", "S11f", "S-PLN",
             "S-E2Ea", "S-E2Eb")


def _test_exists(path, cls, method):
    """The class and the method exist in the file, by ast — text is no proof."""
    try:
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
    except (OSError, SyntaxError):
        return False
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != cls:
            continue
        for inner in node.body:
            if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and inner.name == method:
                return True
        return False
    return False


def _no_duplicate_keys(pairs):
    """json object_pairs_hook: a duplicate key is a refusal, not a last-wins."""
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _load_pending(root, release=False):
    """Every pending control, from `docs/controls/pending.json`.

    A file that is there but unreadable, wrongly shaped, a duplicate key or short
    a field is a refusal: a pending row that cannot be read would let a control
    be forgotten. Under `--release` the file itself is required: a tree that
    carries no pending rows must say so with an empty list, not by omitting the
    file.
    """
    path = os.path.join(repo_root(root), *PENDING_PATH.split("/"))
    if not os.path.isfile(path):
        if release:
            raise RegistryRefused("pending_unreadable",
                                  f"{PENDING_PATH} is missing; --release needs it "
                                  f"present, empty when nothing is pending")
        return []
    try:
        with open(path, "rb") as handle:
            document = json.loads(handle.read().decode("utf-8"),
                                  object_pairs_hook=_no_duplicate_keys)
    except (OSError, ValueError) as exc:
        raise RegistryRefused("pending_unreadable",
                              f"{PENDING_PATH}: {type(exc).__name__}: {exc}") \
            from None
    if not isinstance(document, dict) or document.get("schema") != PENDING_SCHEMA:
        raise RegistryRefused("pending_unreadable",
                              f"{PENDING_PATH}: schema must be {PENDING_SCHEMA!r}")
    rows = document.get("controls")
    if not isinstance(rows, list):
        raise RegistryRefused("pending_unreadable",
                              f"{PENDING_PATH}: controls must be an array")
    for row in rows:
        if not isinstance(row, dict) or any(f not in row for f in PENDING_FIELDS):
            raise RegistryRefused(
                "pending_unreadable",
                f"{PENDING_PATH}: every row needs {list(PENDING_FIELDS)}")
    return rows


def _pending_problems(rows, registered, root):
    """Every static problem with one pending row, as report problems."""
    problems = []
    seen = set()
    for row in rows:
        control = row.get("id")
        if not isinstance(control, str) or not ID_PATTERN.match(control):
            problems.append({"code": "pending_shape", "id": None,
                             "detail": f"id {control!r} is not a stable slug"})
            continue
        if control in seen:
            problems.append({"code": "pending_shape", "id": control,
                             "detail": "two pending rows share this id"})
        seen.add(control)
        if control in registered:
            problems.append({"code": "pending_registered", "id": control,
                             "detail": "a control may not be both registered "
                                       "and pending"})
        owner = row.get("owner_step")
        if owner not in STEP_LIST:
            problems.append({
                "code": "pending_owner_unknown", "id": control,
                "detail": f"owner_step {owner!r} is not a step of the plan "
                          f"({', '.join(STEP_LIST)})"})
        codes = row.get("codes")
        if not isinstance(codes, list):
            problems.append({"code": "pending_shape", "id": control,
                             "detail": "codes lists the refusal codes this row "
                                       "accounts for"})
        elif codes and any(not isinstance(code, str) or not code.strip()
                           for code in codes):
            problems.append({"code": "pending_shape", "id": control,
                             "detail": "every code is a non-empty string"})
        elif len(set(codes)) != len(codes):
            problems.append({"code": "pending_shape", "id": control,
                             "detail": "a code is named twice in one row"})
        if not codes:
            raises = row.get("raises")
            if not isinstance(raises, str) or not raises.strip():
                problems.append({"code": "pending_shape", "id": control,
                                 "detail": "a row with no code names what it "
                                           "raises instead: the exception, or "
                                           "'exit status' for a script"})
        if not isinstance(row.get("requirement"), str) or \
                not row["requirement"].strip():
            problems.append({"code": "pending_shape", "id": control,
                             "detail": "requirement must name the plan id"})
        if not isinstance(row.get("reason"), str) or \
                len(row["reason"].strip()) < DEFER_REASON_MIN:
            problems.append({"code": "pending_shape", "id": control,
                             "detail": "a pending row says why it is not live, "
                                       f"in at least {DEFER_REASON_MIN} characters"})
        module = row.get("module")
        if module is not None:
            if not isinstance(module, str) or not module:
                problems.append({"code": "pending_module_missing", "id": control,
                                 "detail": "module must be a path or null"})
                module = None
            elif not os.path.isfile(os.path.join(repo_root(root),
                                                *module.split("/"))):
                problems.append({"code": "pending_module_missing", "id": control,
                                 "detail": f"{module} does not exist"})
                module = None
        test = row.get("acceptance_test")
        if module is None:
            if test is not None:
                problems.append({
                    "code": "pending_test_missing", "id": control,
                    "detail": "a control that is not built names no test"})
            continue
        match = TEST_PATTERN.match(str(test or ""))
        if not match:
            problems.append({"code": "pending_test_missing", "id": control,
                             "detail": "acceptance_test must be "
                                       "path::Class::test_method"})
            continue
        path = os.path.join(repo_root(root), *match.group("path").split("/"))
        if not os.path.isfile(path) or not _test_exists(
                path, match.group("cls"), match.group("method")):
            problems.append({"code": "pending_test_missing", "id": control,
                             "detail": f"{test} is not a test in the tree "
                                       f"(found by ast, not by name)"})
    return problems


def _pending_at_base(root, base):
    """The pending ids the base commit has; None when the base has no such file.

    `git ls-tree` is what tells "the base predates the pending file" (None) from
    everything else, and everything else is `base_unreadable`: a git error, a
    timeout, bytes that are not UTF-8, JSON that does not parse (a duplicate key
    included) or a shape that is not this schema. A base file that is broken
    cannot be produced by a merged PR — the head refuses to add one — so this
    never blocks a repair.
    """
    if not base:
        return None
    try:
        listing = subprocess.run(
            ["git", "-C", root, "ls-tree", "-r", "--name-only", base, "--",
             PENDING_PATH], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RegistryRefused("base_unreadable",
                              f"ls-tree at {base}: {type(exc).__name__}: {exc}") \
            from None
    if listing.returncode != 0:
        raise RegistryRefused("base_unreadable",
                              f"ls-tree at {base}: "
                              f"{(listing.stderr or '').strip()[-200:]}")
    if not (listing.stdout or "").strip():
        return None
    try:
        run = subprocess.run(["git", "-C", root, "show", f"{base}:{PENDING_PATH}"],
                             capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RegistryRefused("base_unreadable",
                              f"{base}:{PENDING_PATH}: {type(exc).__name__}: {exc}") \
            from None
    if run.returncode != 0:
        raise RegistryRefused("base_unreadable",
                              f"{base}:{PENDING_PATH} cannot be read")
    try:
        text = (run.stdout or b"").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RegistryRefused("base_unreadable",
                              f"{base}:{PENDING_PATH}: not UTF-8: {exc}") from None
    try:
        document = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except ValueError as exc:
        raise RegistryRefused("base_unreadable",
                              f"{base}:{PENDING_PATH}: {exc}") from None
    if not isinstance(document, dict) or document.get("schema") != PENDING_SCHEMA:
        raise RegistryRefused("base_unreadable",
                              f"{base}:{PENDING_PATH}: not a "
                              f"{PENDING_SCHEMA!r} document")
    rows = document.get("controls")
    if not isinstance(rows, list):
        raise RegistryRefused("base_unreadable",
                              f"{base}:{PENDING_PATH}: controls is not an array")
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise RegistryRefused("base_unreadable",
                                  f"{base}:{PENDING_PATH}: a row names no id")
        ids.add(row["id"])
    return ids



def _is_commit(root, sha):
    if not sha or sha.strip() == ZERO_SHA:
        return False
    try:
        run = subprocess.run(["git", "-C", root, "cat-file", "-e", sha + "^{commit}"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return run.returncode == 0


def resolve_base(root=None):
    """(base, source, code) for this run.

    On a **pull request** (`GITHUB_EVENT_NAME=pull_request`) only the pull
    request's base counts: an empty, unknown or unreachable value is
    `base_unreadable` and there is no fallback, because a fallback could compare
    against a base that never had the registry and let a control vanish. On a
    **push** a zero or unreachable previous head may fall back to the merge base
    with `origin/main`.
    """
    root = repo_root(root)
    event = os.environ.get("GITHUB_EVENT_NAME") or ""
    pr_base = os.environ.get("BVH_BASE_SHA")
    push_head = os.environ.get("BVH_BASE_SHA_PUSH")
    if event == "pull_request":
        if _is_commit(root, pr_base):
            return pr_base, "pr-base", None
        return None, "pr-base", "base_unreadable"
    for source, value in (("pr-base", pr_base), ("push-before", push_head)):
        if _is_commit(root, value):
            return value, source, None
    try:
        run = subprocess.run(["git", "-C", root, "merge-base", "origin/main", "HEAD"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None, None, "base_unreadable"
    if run.returncode == 0 and run.stdout.strip():
        return run.stdout.strip(), "merge-base(origin/main, HEAD)", None
    return None, None, "base_unreadable"


def check(root=None, path=None, base=None, local=False, release=False):
    """The CI answer: set equality, the shape, the exemptions and retirement."""
    root = repo_root(root)
    resolved = registry_path(root, path)
    marked, scan_problems, check_clis = scan_modules(root)
    source = "argument" if base else None
    resolution = None
    if base is None and not local:
        base, source, resolution = resolve_base(root)
    report = {"ok": False, "root": root, "registry": resolved,
              "problems": list(scan_problems), "notes": [], "retired": [],
              "demoted": [],
              "base": base or ("local" if local else None),
              "base_source": source or ("local" if local else None)}
    if base is None and not local:
        # A comparison without a base proves nothing; it is never skipped.
        report.update(code=resolution or "base_missing",
                      detail="no usable base to compare with (on a pull request "
                             "only the pull request's base counts)")
        return report
    try:
        entries, notes = load(root, path, strict=False)
        exempt = _load_exempt(root)
        retired = _load_retired(root)
        pending = _load_pending(root, release=release)
    except gate_base.InputRefused as exc:
        # An absent or unreadable exempt/retired file is a refusal with its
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
        pending=len(pending),
        unregistered=[{"id": control, "files": sorted(set(marked[control]))}
                      for control in unregistered],
        unregistered_count=len(unregistered),
        dangling=dangling, dangling_count=len(dangling))
    # Every control that is not live is in the pending file, and every pending
    # row is checkable: a row that names a missing module, a test that does not
    # exist, a step the plan does not have or an id that is registered anyway is
    # a refusal of its own.
    report["problems"].extend(_pending_problems(pending, registered, root))

    # CTL-6: only a calibrated gate blocks. The record is read here, on the
    # shipped check, so an uncalibrated blocking gate reds the control registry.
    report["problems"].extend(_calibration_problems(root, base))

    # A check CLI with no markers must be a reviewed exemption.
    unexempted = [rel for rel in check_clis if rel not in exempt]
    if unexempted:
        report["problems"].append({"code": "control_module_unregistered",
                                   "detail": sorted(unexempted)})
    stale = sorted(set(exempt) - set(check_clis))
    if stale:
        report["problems"].append({"code": "control_exempt_stale",
                                   "detail": stale})

    # A control recorded as retired may not also be registered.
    for control in sorted(set(retired) & registered):
        report["problems"].append({"code": "control_retired_shape", "id": control,
                                   "detail": "recorded as retired and still "
                                             "registered"})
    for control, reason in sorted(retired.items()):
        report["retired"].append({"id": control, "reason": reason})
    # A deferred control says why it was demoted.
    for entry in entries:
        if entry.state != "deferred":
            continue
        reason = (entry.data.get("defer_reason") or "").strip()
        if len(reason) < DEFER_REASON_MIN:
            report["problems"].append({
                "code": "control_demoted_without_reason", "id": entry.id,
                "detail": f"a deferred control names the reason it is not live, in "
                          f"a sentence of at least {DEFER_REASON_MIN} characters"})

    try:
        base_ids = _base_ids(root, base, report)
    except RegistryRefused as exc:
        report.update(code=exc.code, detail=exc.detail)
        return report
    base_states = report.get("base_states") or {}
    entry_by_id = {entry.id: entry.data for entry in entries}
    if report.get("base_has_registry") is False:
        # Nothing to compare with there: reported by name, never hidden, and
        # green only because no registry existed at that base.
        report["notes"].append({
            "code": "base_without_registry",
            "detail": f"{report['base']} has no {REGISTRY_DIR}/, so there was no "
                      f"control to compare with; green only for a base that "
                      f"predates the registry (the limit until the sprint 1 "
                      f"admission)"})
    if base_ids is not None:
        for control in sorted(base_ids & registered):
            if registered_state.get(control) != "deferred":
                continue
            base_state = base_states.get(control, "absent")
            if base_state == "deferred":
                # Deferred at the base too: the record is not new in this change.
                report["problems"].append({
                    "code": "control_demoted_without_reason", "id": control,
                    "detail": "still deferred and the base already said so; a "
                              "demotion needs a reason that is new in this change"})
                continue
            report["demoted"].append({"id": control, "base_state": base_state,
                                      "here": "deferred",
                                      "reason": entry_by_id[control].get(
                                          "defer_reason", "")})
        for control in sorted(base_ids - registered):
            if control not in retired:
                report["problems"].append({
                    "code": "control_retired_unrecorded", "id": control,
                    "detail": f"{control} was in the base registry and is gone; "
                              f"record it in {RETIRED_PATH} with a reason"})

    # A pending row the base had, that is gone here and is not live here, was
    # dropped rather than resolved: forgetting a control is a refusal.
    try:
        base_pending = _pending_at_base(root, base)
    except RegistryRefused as exc:
        report.update(code=exc.code, detail=exc.detail)
        return report
    if base_pending is not None:
        # Only a control that is live here resolves a pending row; a deferred
        # entry does not, so a row demoted into the registry and then dropped
        # still counts as vanished.
        here = {row.get("id") for row in pending
                if isinstance(row.get("id"), str)} | {
            entry.id for entry in entries if entry.state == "live"}
        for control in sorted(base_pending - here):
            report["problems"].append({
                "code": "pending_vanished", "id": control,
                "detail": f"{control} was pending at {base} and is neither pending "
                          f"nor registered here; a pending control is resolved by "
                          f"registering it, never by deleting the row"})

    if release and (report["pending"] or report["deferred"]):
        report["problems"].append({
            "code": "release_refused",
            "detail": f"{report['pending']} pending and {report['deferred']} "
                      f"deferred control(s) remain; --release refuses a tree that "
                      f"still carries a control that is not live"})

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
    parser.add_argument("--base", default=None,
                        help="the base commit to compare with (default: "
                             "$BVH_BASE_SHA, else $BVH_BASE_SHA_PUSH)")
    parser.add_argument("--local", action="store_true",
                        help="compare nothing, and say so in the report")
    parser.add_argument("--release", action="store_true",
                        help="refuse a tree that still carries a pending or "
                             "deferred control (the final gate; CI does not use it)")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    report = check(root=args.root, path=args.registry, base=args.base,
                   local=args.local, release=args.release)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
