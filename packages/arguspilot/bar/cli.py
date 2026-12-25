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

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import admission  # noqa: E402
import drift  # noqa: E402
import interfaces as ifc  # noqa: E402
import inventory  # noqa: E402
import manifest  # noqa: E402
import refusal  # noqa: E402
import suite  # noqa: E402

INTERFACE = "BarCli"
#: The controls this module is the live implementation of (CTL-1).
CONTROLS = ("ctl-cou-4-council-import",)

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_INPUT = 2
#: The council modules the bar must never reach (COU-4, TRK-2's port list).
COUNCIL = ("council_verify", "council_classify", "council_packet", "convene_council",
           "disproof_verify")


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
    problems = manifest.reasons(one)
    if not args.execute:
        document = {"ok": not problems, "problems": [p.as_dict() for p in problems],
                    "plan": manifest.applied(one),
                    "note": "no step was run; --run runs them"}
        if problems:
            document["code"] = problems[0].code
        _emit(document)
        return EXIT_OK if not problems else EXIT_REFUSED
    answer = manifest.run(one, cwd=args.root)
    document = answer.as_dict()
    if answer.problems:
        document["code"] = answer.problems[0].code
    _emit(document)
    return EXIT_OK if answer.ok else EXIT_REFUSED


def cmd_merge(args):
    if args.base == admission.MAIN:
        reason = refusal.make("merge_main_refused", admission.MAIN,
                              "an admission is merged by the owner")
        _emit({"ok": False, "code": reason.code, "reasons": [reason.as_dict()]})
        return EXIT_REFUSED
    _emit({"ok": True, "base": args.base,
           "note": "a step PR is merged by the train, which S5 hands the queue"})
    return EXIT_OK


def council_imports(root):
    """Every `.py` under `root` that imports a council or disproof module."""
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
                    names = [one.name.split(".")[0] for one in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [(node.module or "").split(".")[0]]
                else:
                    continue
                for one in names:
                    if one in COUNCIL:
                        found.append("%s: %s" % (path, one))
    return found


def cmd_council(args):
    found = council_imports(args.root or _HERE)
    document = {"ok": not found, "root": args.root or _HERE, "found": found}
    if found:
        document["code"] = "council_read"
    _emit(document)
    return EXIT_OK if not found else EXIT_REFUSED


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
    one = reader.tick(now=body.get("now") or 1000.0, refs=tuple(refs))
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
    push.add_argument("--root", default=os.path.dirname(_REPO))
    push.add_argument("--run", dest="execute", action="store_true")
    push.set_defaults(handler=cmd_prepush)

    merge = sub.add_parser("merge", help="the merge policy for a base ref")
    merge.add_argument("--base", required=True)
    merge.set_defaults(handler=cmd_merge)

    council = sub.add_parser("council", help="no council module on the bar's path")
    council.add_argument("--root", default=None)
    council.set_defaults(handler=cmd_council)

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
