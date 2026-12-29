"""The bar's shipped entry point: every verb S5 owns, one command each.

    python packages/arguspilot/bar/cli.py check  --scene <file.json>
    python packages/arguspilot/bar/cli.py suite  [--seed N --count M]
    python packages/arguspilot/bar/cli.py prepush [--run]
    python packages/arguspilot/bar/cli.py merge  --base <ref>
    python packages/arguspilot/bar/cli.py council [--root <dir>]
    python packages/arguspilot/bar/cli.py drift  --settings <file.json>

Exit 0 is a pass, 1 a refusal and 2 a refusal of its own input (argv, a file it
cannot read). `check` prints one JSON object whose `code` is the first reason, so
the control registry can seed it and read the code back; `suite` prints the whole
run and its own `ok`.
"""
import argparse
import ast
import json
import os
import sys
import shutil
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _PKG, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import admission  # noqa: E402
import drift  # noqa: E402
import interfaces as ifc  # noqa: E402
import inventory  # noqa: E402
import manifest  # noqa: E402
import outbound_gate  # noqa: E402
import refs  # noqa: E402
import refusal  # noqa: E402
import suite  # noqa: E402

INTERFACE = "BarCli"
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-cou-4-council-import",)

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_INPUT = 2
#: The council modules the bar must never reach (COU-4, TRK-2's port list).
#: Any dotted part of an import that starts with one of these is a council or
#: disproof module (`H`-class finding B8: the old skill's five names were a list,
#: not a rule).
COUNCIL_PREFIXES = ("council", "disproof")
COUNCIL_EXTRA = {"convene_council"}


def _emit(document):
    print(json.dumps(document, sort_keys=True, indent=2))


def _read_json(path, call):
    try:
        with open(path, encoding="utf-8-sig") as handle:
            return json.load(handle)
    except OSError as exc:
        raise refusal.BarRefused(call, ifc.ARGUMENT_MISSING,
                                 "%s: %s" % (path, type(exc).__name__))
    except ValueError as exc:
        raise refusal.BarRefused(call, ifc.REQUEST_INVALID,
                                 "%s is not JSON: %s" % (path, type(exc).__name__))


def cmd_check(args):
    scene = _read_json(args.scene, "check")
    if not isinstance(scene, dict):
        raise refusal.BarRefused("check", ifc.REQUEST_INVALID,
                                 "the scene is not an object")
    case = suite.Case(scene.get("name") or args.scene, (), scene)
    one = suite.run_case(case)
    document = {"ok": one["ok"], "approved": one["approved"],
                "codes": one["codes"], "name": one["name"],
                "necessity": one.get("necessity", "unknown"),
                "override": list(one.get("override") or ()),
                "host": one["host"]}
    if one["codes"]:
        document["code"] = one["codes"][0]
        document["reason"] = one["codes"][0]
    _emit(document)
    return EXIT_OK if one["approved"] else EXIT_REFUSED


def cmd_suite(args):
    if args.count and args.seed is None:
        raise refusal.BarRefused("suite", ifc.ARGUMENT_MISSING,
                                 "--count needs --seed")
    one = suite.everything(args.seed, args.count)
    _emit(one)
    return EXIT_OK if one["ok"] else EXIT_REFUSED


def _text_file(path):
    with open(path, encoding="utf-8-sig") as handle:
        return handle.read()


def _added_paths(args):
    """The commit's added paths: the file the caller names, or git's own answer."""
    if not args.paths:
        return manifest.added_paths(args.root, args.base)
    try:
        listed = _read_json(args.paths, "prepush")
    except (OSError, ValueError):
        raise manifest.ManifestRefused("paths_unread",
                                       "%s cannot be read" % args.paths)
    except refusal.BarRefused as exc:
        raise manifest.ManifestRefused("paths_unread", str(exc))
    if isinstance(listed, list):
        paths = listed
    elif isinstance(listed, dict) and isinstance(listed.get("paths"), list):
        paths = listed["paths"]
    else:
        raise manifest.ManifestRefused(
            "paths_unread", "%s is not a list of paths" % args.paths)
    if any(not isinstance(one, str) or not one for one in paths):
        raise manifest.ManifestRefused(
            "paths_unread", "%s holds an entry that is not a path" % args.paths)
    return tuple(paths)


def cmd_prepush(args):
    try:
        body = _text_file(os.path.join(args.root, "docs", "ab", "manifest.json"))
        prepush = _text_file(os.path.join(args.root, ".bvh", "prepush.json"))
        bodies = {}
        for paths in (inventory.mapping(prepush)[0] or {}).values():
            for path in paths:
                try:
                    bodies[path] = _text_file(os.path.join(args.root, path))
                except OSError:
                    pass
        one = manifest.load(body, prepush, source="the tree",
                            workflow_bodies=bodies)
    except OSError as exc:
        reason = refusal.make("manifest_missing", args.root,
                              "%s: %s" % (type(exc).__name__, exc.strerror))
        _emit({"ok": False, "code": reason.code, "reasons": [reason.as_dict()]})
        return EXIT_REFUSED
    entries, list_state, where = manifest.read_denylist(args.denylist)
    if list_state.startswith("unreadable"):
        reason = refusal.make("denylist_unread", where,
                              "the machine-local list is there and says %r"
                              % list_state)
        _emit({"ok": False, "code": reason.code, "reasons": [reason.as_dict()],
               "denylist": {"where": where, "state": list_state}})
        return EXIT_REFUSED
    try:
        added = _added_paths(args)
    except manifest.ManifestRefused as exc:
        reason = refusal.make("paths_unread", args.paths or args.root, exc)
        _emit({"ok": False, "code": reason.code, "reasons": [reason.as_dict()],
               "denylist": {"where": where, "state": list_state or "read"}})
        return EXIT_REFUSED
    denied = manifest.denied(added, entries)
    problems = [refusal.make("commit_denied", path,
                             "the machine-local list names %r" % entry)
                for path, entry in denied]
    problems += list(manifest.reasons(one))
    if one is not None:
        # MRG-2 R9: a required CI job with no pre-push step is red, not skipped
        for job in one.uncovered():
            problems.append(refusal.make(
                "manifest_missing_job", job.name,
                "the %r workflow's job %r has no step in %s, so a push would "
                "not run it" % (job.workflow, job.name,
                                inventory.PREPUSH_PATH)))
    listed_state = {"where": where, "state": list_state or "read",
                    "denied": [list(pair) for pair in denied]}
    if not args.execute or problems:
        document = {"ok": not problems,
                    "problems": [one.as_dict() for one in problems],
                    "plan": manifest.applied(one), "denylist": listed_state,
                    "note": ("no step was run: the plan refuses (MRG-2)"
                             if args.execute else
                             "no step was run; --run runs them")}
        if problems:
            document["code"] = problems[0].code
        _emit(document)
        return EXIT_OK if not problems else EXIT_REFUSED
    answer = manifest.run(one, cwd=args.root, added=added, entries=entries,
                          list_state=list_state or "read")
    document = answer.as_dict()
    document["denylist"] = listed_state
    if answer.problems:
        document["code"] = answer.problems[0].code
    _emit(document)
    return EXIT_OK if answer.ok else EXIT_REFUSED


def cmd_merge(args):
    base = refs.normalise(args.base, "merge")
    if base == admission.MAIN:
        reason = refusal.make("merge_main_refused", admission.MAIN,
                              "an admission is merged by the owner")
        _emit({"ok": False, "code": reason.code, "reasons": [reason.as_dict()]})
        return EXIT_REFUSED
    _emit({"ok": True, "base": base,
           "note": "a step PR is merged by the train, which S5 hands the queue"})
    return EXIT_OK


DYN_IMPORT = ("import_module", "__import__", "load_module")
#: Calls that take a *verb* or a path, never a module name.
VERB_CALLS = ("add_parser", "add_argument", "ArgumentParser", "join", "makedirs")


def _verb_call(node):
    func = node.func
    name = func.id if isinstance(func, ast.Name) else (
        func.attr if isinstance(func, ast.Attribute) else "")
    return name in VERB_CALLS


def _dynamic_import(node):
    """Is this call one of the ways a module is imported by a text name?"""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in DYN_IMPORT
    if isinstance(func, ast.Attribute):
        return func.attr in DYN_IMPORT
    return False


def _council_name(dotted):
    """Is any part of this dotted name a council or disproof module?"""
    for part in str(dotted or "").split("."):
        bare = part.strip()
        if not bare:
            continue
        if bare in COUNCIL_EXTRA:
            return bare
        for prefix in COUNCIL_PREFIXES:
            if bare == prefix or bare.startswith(prefix):
                return bare
    return None


def council_imports(root):
    """Every `.py` under `root` that imports a council or disproof module.

    By prefix over every dotted part, so `import council`, `from arguspilot
    import council_policy` and `import arguspilot.council` are all found; and by
    the text a dynamic import is given (`importlib.import_module("council")`,
    `__import__("council")`), so a name assembled at run time is still named.
    """
    found = []
    for folder, _dirs, files in os.walk(root):
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            path = os.path.join(folder, name)
            try:
                tree = ast.parse(open(path, encoding="utf-8-sig").read())
            except (OSError, SyntaxError, UnicodeError):
                found.append(path)
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [one.name for one in node.names]
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    names = [module] + ["%s.%s" % (module, one.name)
                                        for one in node.names]
                elif isinstance(node, ast.Call) and _dynamic_import(node) \
                        and not _verb_call(node):
                    names = []
                    for argument in node.args:
                        if isinstance(argument, ast.Constant) and \
                                isinstance(argument.value, str):
                            names.append(argument.value)
                else:
                    continue
                for one in names:
                    hit = _council_name(one)
                    if hit:
                        found.append("%s: %s" % (path, hit))
    return found


def cmd_council(args):
    found = council_imports(args.root or _HERE)
    document = {"ok": not found, "root": args.root or _HERE, "found": found}
    if found:
        document["code"] = "council_read"
    _emit(document)
    return EXIT_OK if not found else EXIT_REFUSED


def _temp_store():
    """A control store in a temporary folder, for a scene that needs one."""
    import receipt_store
    return receipt_store.scene_store()


def cmd_gate(args):
    """One write through `OutboundGate`: the path every bar write takes."""
    return outbound_gate.scene(["--scene", args.scene])


class _SceneHost:
    """The little a receipts scene needs of a host: the head and its tree."""

    def __init__(self, head, tree):
        self.head = head
        self.tree = tree

    def tree_of(self, rev):
        if self.tree is None:
            raise ifc.InterfaceRefused("CodeHost", "tree_of",
                                       ifc.NOT_IMPLEMENTED, "no tree")
        return self.tree

    def pr_state(self, number):
        return type("P", (), {"head_sha": self.head})()


def cmd_receipts(args):
    """The hook's receipt reader over a scene; a store mode is the store's own."""
    import receipt_store
    body = _read_json(args.scene, "receipts")
    if not isinstance(body, dict):
        raise refusal.BarRefused("receipts", ifc.REQUEST_INVALID,
                                 "the scene is not an object")
    mode = str(body.get("mode") or "read")
    if mode != "read" or any(key in body
                             for key in ("no_store", "issue_null", "busy",
                                         "no_events")):
        return receipt_store.scene(["--scene", args.scene])
    import sys as _sys
    _gov = os.path.join(_PKG, "gov")
    if _gov not in _sys.path:
        _sys.path.insert(0, _gov)
    import bar_hook
    import ledger as ledger_module
    folder, conn = _temp_store()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO tickets(key, title, state, opened_at, "
            "updated_at) VALUES(?,?,?,?,?)",
            ("PROJ-1", "a ticket", "CODING", "2026-12-21T00:00:00",
             "2026-12-21T00:00:00"))
        conn.commit()
        head = str(body.get("head") or "a" * 40)
        scene_host = _SceneHost(head, body.get("tree"))
        reader = bar_hook._receipts_reader({}, conn, conn, scene_host, None)
        try:
            problems = reader(scene_host.pr_state(1))
        except Exception as exc:                   # noqa: BLE001 - one refusal
            _emit({"ok": False, "code": getattr(exc, "code", "adapter_unknown"),
                   "detail": str(exc)[:200]})
            return EXIT_REFUSED
        if problems:
            _emit({"ok": False, "code": problems[0].code,
                   "reasons": [one.as_dict() for one in problems]})
            return EXIT_REFUSED
        _emit({"ok": True, "receipts": "validated"})
        return EXIT_OK
    finally:
        conn.close()
        shutil.rmtree(folder, ignore_errors=True)


def cmd_drift(args):
    body = _read_json(args.settings, "drift")
    if not isinstance(body, dict):
        raise refusal.BarRefused("drift", ifc.REQUEST_INVALID,
                                 "the settings file is not an object")
    refs = body.get("refs") or {}
    stated = {}
    for ref, entries in refs.items():
        stated[ref] = [ifc.SettingView(one[0], one[1],
                                       one[2] if len(one) > 2 else None)
                       for one in entries or ()]
    reader = drift.Reader(read=lambda ref: stated.get(ref, ()),
                          expected=body.get("expected") or {})
    # MRG-4: every onboarded ref is read, even one this file does not list
    one = reader.tick(now=body.get("now") or 1000.0,
                      refs=drift.with_expected(tuple(refs),
                                               body.get("expected") or {}),
                      tags=tuple(body.get("tags") or ()),
                      recorded_tags=tuple(body.get("recorded_tags") or ()))
    document = one.as_dict()
    document["ok"] = not one.reasons
    if one.reasons:
        document["code"] = one.reasons[0].code
    _emit(document)
    return EXIT_OK if not one.reasons else EXIT_REFUSED


def main(argv=None):
    parser = argparse.ArgumentParser(description="the governor's merge bar (S5)")
    sub = parser.add_subparsers(dest="verb")

    check = sub.add_parser("check", help="evaluate one scene")
    check.add_argument("--scene", required=True)
    check.set_defaults(handler=cmd_check)

    batch = sub.add_parser("suite", help="the refusal-test suite")
    batch.add_argument("--seed", type=int, default=None)
    batch.add_argument("--count", type=int, default=None)
    batch.set_defaults(handler=cmd_suite)

    push = sub.add_parser("prepush", help="the pre-push plan, or the run")
    push.add_argument("--root", default=_REPO)
    push.add_argument("--run", dest="execute", action="store_true")
    push.add_argument("--paths", default=None,
                      help="the commit's added paths: a JSON list or {paths: []}")
    push.add_argument("--base", default=None,
                      help="the commit's base for git's own path read "
                           "(default: the upstream, else origin/main)")
    push.add_argument("--denylist", default=None,
                      help="the machine-local list (default: paths.get('state'))")
    push.set_defaults(handler=cmd_prepush)

    merge = sub.add_parser("merge", help="the merge policy for a base ref")
    merge.add_argument("--base", required=True)
    merge.set_defaults(handler=cmd_merge)

    council = sub.add_parser("council", help="no council module on the bar's path")
    council.add_argument("--root", default=None)
    council.set_defaults(handler=cmd_council)

    gate_parser = sub.add_parser("gate", help="one write through the outbound gate")
    gate_parser.add_argument("--scene", required=True)
    gate_parser.set_defaults(handler=cmd_gate)

    receipts_parser = sub.add_parser("receipts",
                                     help="the hook's receipt reader over a scene")
    receipts_parser.add_argument("--scene", required=True)
    receipts_parser.set_defaults(handler=cmd_receipts)

    one_drift = sub.add_parser("drift", help="one drift read over a settings file")
    one_drift.add_argument("--settings", required=True)
    one_drift.set_defaults(handler=cmd_drift)

    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_usage()
        return EXIT_INPUT
    try:
        return handler(args)
    except refusal.BarRefused as exc:
        _emit({"ok": False, "code": exc.code, "detail": exc.detail})
        return EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
