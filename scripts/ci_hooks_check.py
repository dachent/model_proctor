#!/usr/bin/env python3
"""ci_hooks_check — the hooks check, repeated in CI on a scratch repository.

CTL-4 (5 #31, 5 #7): the hooks were silently disabled once, so the check runs at
a lane's start and at pre-push, and CI repeats it. This repository's own checkout
has no `core.hooksPath` (the hooks are the governed repo's, not the harness's), so
the CI repeat is the rule itself: a scratch repository, one hook that refuses the
seeded file and passes the clean one, then the same repository with an empty hook
— the shipped `core/hooks_check.py` must accept the first and refuse the second.

Exit 0 only when both hold; any other answer is printed with its code and 1. An
argument this script does not take is refused with a usage line and exit 2.
Stdlib and git only.
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
HOOKS_CHECK = _REPO / "core" / "hooks_check.py"
#: The control this module carries (docs/controls/registry names it).
CONTROLS = ("ctl-4-ci-repeat-of-the-hooks-check",)

#: The hook a scratch repository gets: an honest pre-push hook over the commit
#: git is pushing — the probe makes a real push, so the hook sees the repository.
GOOD_HOOK = """#!/bin/sh
# the same rule as the shipped hook, resolved the same way
set -eu
H=$(git config --get bvh.harness || true)
exec python -B "${H:+$H/}core/hooks_check.py" --pre-push --remote "${1:-}"   --url "${2:-}" --repo .
"""

#: An empty hook: more than whitespace, no rule at all.
EMPTY_HOOK = """#!/bin/sh
"""


def _module():
    spec = importlib.util.spec_from_file_location("_hooks_check_ci", HOOKS_CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=120)


def _scratch(folder, hook_text):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    repo = folder / "repo"
    repo.mkdir()
    _git(["init", "-q", str(repo)], folder)
    # a target project names the installed harness
    _git(["config", "bvh.harness", str(Path(__file__).resolve().parents[1])],
         str(repo))
    # the probe works on a worktree of HEAD, so the scratch tree has one commit
    (repo / "README").write_text("a fixture\n", encoding="utf-8")
    _git(["add", "-A"], str(repo))
    _git(["-c", "user.name=ci", "-c", "user.email=ci@example.invalid",
          "commit", "-qm", "the base"], str(repo))
    hooks = repo / ".githooks"
    hooks.mkdir()
    (hooks / "pre-push").write_text(hook_text, encoding="utf-8", newline="")
    _git(["config", "core.hooksPath", ".githooks"], str(repo))
    return repo


def run(folder=None, good_hook=None):
    """The two answers one CI run needs: a good hook passes, an empty one is refused.

    `good_hook` is the hook the scratch repository gets first (the built-in one
    by default): a seed hands one that accepts the seeded commit, and the answer is
    `hook_did_not_refuse` — the repeat refuses when its own check does.
    """
    module = _module()
    here = Path(tempfile.mkdtemp(prefix="ctl4-ci-", dir=folder))
    try:
        seeded = here / "seeded.txt"
        # a digit in the value: an all-letters value is a name, not a secret
        seeded.write_text("api_key = bvh%s1\n" % ("a" * 36), encoding="utf-8",
                          newline="")
        clean = here / "clean.txt"
        clean.write_text("nothing to see\n", encoding="utf-8", newline="")
        good_repo = _scratch(here / "good", good_hook or GOOD_HOOK)
        empty_repo = _scratch(here / "empty", EMPTY_HOOK)
        answers = {}
        try:
            good = module.probe(good_repo, "pre-push", str(seeded), str(clean))
            answers["good"] = {"ok": good.ok, "code": good.code,
                               "detail": good.detail}
        except module.HookRefused as exc:
            answers["good"] = {"ok": False, "code": exc.code,
                               "detail": exc.detail}
        try:
            empty = module.check(empty_repo, hook="pre-push")
            answers["empty"] = {"ok": empty.ok, "code": empty.code,
                                "detail": empty.detail}
        except module.HookRefused as exc:
            answers["empty"] = {"ok": False, "code": exc.code,
                                "detail": exc.detail}
        good_ok = answers["good"]["ok"] is True
        empty_refused = answers["empty"]["ok"] is False
        code = None
        if not good_ok:
            code = answers["good"]["code"] or "hook_did_not_refuse"
        elif not empty_refused:
            code = "empty_hook_accepted"
        return {"schema": "bvh.ci.hooks/1",
                "ok": good_ok and empty_refused, "code": code,
                "good_hook_passes": good_ok,
                "empty_hook_refused": empty_refused, "answers": answers}
    finally:
        shutil.rmtree(str(here), ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="ci_hooks_check",
        description="the hooks check repeated on a scratch repository (CTL-4)")
    parser.add_argument("--in", dest="folder", metavar="FOLDER", default=None,
                        help="the scratch folder (default: a temporary one)")
    parser.add_argument("--hook-file", dest="hook_file", metavar="FILE",
                        default=None,
                        help="the hook body to prove with (default: the pair)")
    # an unknown flag is refused with this usage line and exit 2 (neon 12a):
    # before this the loop took anything for good and ran the check anyway
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    folder = args.folder
    hook_file = args.hook_file
    hook_text = None
    if hook_file:
        try:
            hook_text = Path(hook_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(json.dumps({"ok": False, "code": "hook_unreadable",
                              "detail": "%s: %s" % (type(exc).__name__, exc)},
                             indent=2, sort_keys=True))
            return 1
    try:
        answer = run(folder, hook_text)
    except Exception as exc:                     # noqa: BLE001 - one named refusal
        print(json.dumps({"ok": False, "code": getattr(exc, "code", None)
                          or type(exc).__name__, "detail": str(exc)[:400]},
                         indent=2, sort_keys=True))
        return 1
    print(json.dumps(answer, indent=2, sort_keys=True))
    return 0 if answer["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
