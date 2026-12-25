#!/usr/bin/env python3
"""check_sprint_manifest — a sprint's A/B pre-registration, judged by the tree.

AB-1 R10/R13: a sprint's A/B is pre-registered before its B run is spent. The
pre-registration lives in the repository — `evals/ab/<sprint>/manifest.json` —
so it can be checked by code, and this is that code. It answers one question:
may this document be read as the sprint's own, or can it not be judged?

The document, and what each field is held to:

    {"schema": "bvh.ab.sprint/1",
     "sprint": "s2",                       # the folder it lives in
     "base":  "<40 hex>",                  # the frozen head the sprint started
                                           # from: a commit of this repository,
                                           # an ancestor of --head
     "manifest": "docs/ab/manifest.json",  # the tree manifest both arms read
     "outputs": ["replay/r1.json", ...],   # exactly that manifest's outputs
     "generators": [{"path": ..., "sha256": ...}],  # each at --head, by digest
     "note": "..."}

Sprint 1 collected its A/B by hand (`docs/steps/S11-inc-B.md`): the host's runs,
attempts and pull requests, the pinned summary, the three arms. What is checked
by code here is the half a tree can answer — the base, the outputs and the
generators; the host's saved answers and the pinned summary are still written by
hand and verified only where `core/sprint_ab.py` reconciles them. The report
says which half is which.

Exit: 0 the pre-registration is judgeable, 1 it cannot be judged and `refused`
names why, 2 the command itself was called wrongly.

Stdlib only, Python 3.10.

CLI:
  python scripts/check_sprint_manifest.py check \\
      --manifest evals/ab/s2/manifest.json [--repo .] [--head HEAD] \\
      [--json-out <file>]
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("s11-s2-sprint-manifest-generator-digest",)

SCHEMA = "bvh.ab.sprint/1"
TREE_MANIFEST = "docs/ab/manifest.json"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
#: What a tree cannot answer, and therefore what this check names as it goes.
NAMED = (
    "the host's saved runs and attempts (runs.json, attempts/*.json): written by "
    "hand, reconciled by core/sprint_ab.py only against git",
    "the pinned check's summary (pinned.json): written by hand, no host API",
    "the owner's waivers: read by the compare from the spec, not from here",
)


class Refused(RuntimeError):
    """The pre-registration cannot be judged; `code` names the rule."""

    def __init__(self, code, detail=""):
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code, self.detail = code, detail


def _refuse(code, detail=""):
    raise Refused(code, detail)


def _git(repo, argv):
    """(returncode, stdout bytes or None) of one git call; None when git is absent."""
    try:
        done = subprocess.run(["git", "-C", str(repo)] + list(argv),
                              capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    return done.returncode, (done.stdout if done.returncode == 0 else None)


def repository(repo):
    """Is `repo` the top of a git tree? A tree that is not one is named, not refused."""
    code, _out = _git(repo, ["rev-parse", "--show-toplevel"])
    return code == 0


def blob(repo, head, path, code="sprint_manifest_invalid"):
    """The bytes of `path` at `head`, else in the working tree; absent is a refusal."""
    if head:
        code_ok, out = _git(repo, ["cat-file", "-p", "%s:%s" % (head, path)])
        if code_ok == 0 and out is not None:
            return out
        if code_ok == 0:
            return b""
    full = os.path.join(str(repo), *str(path).split("/"))
    try:
        return Path(full).read_bytes()
    except OSError:
        _refuse(code, "%s is not in the tree (nor beside the working copy)" % path)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _relative(path):
    return isinstance(path, str) and path and not path.startswith("/") \
        and "\\" not in path and ":" not in path and ".." not in path.split("/")


def _tree_outputs(repo, head):
    """The outputs of the tree manifest both arms read."""
    data = blob(repo, head, TREE_MANIFEST)
    try:
        document = json.loads(data.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        _refuse("sprint_manifest_invalid",
                "%s at this tree is not JSON" % TREE_MANIFEST)
    if not isinstance(document, dict) or not isinstance(document.get("outputs"), list):
        _refuse("sprint_manifest_invalid",
                "%s names no outputs" % TREE_MANIFEST)
    return [one for one in document["outputs"] if isinstance(one, str)]


def check(document, repo, head=None, folder=None):
    """(named, refused) for one sprint manifest: what was checked and what was not.

    `folder` is the sprint's own directory name, held against the document's
    `sprint` so a copied file cannot claim another sprint.
    """
    if not isinstance(document, dict):
        _refuse("sprint_manifest_invalid", "the manifest is not an object")
    if document.get("schema") != SCHEMA:
        _refuse("sprint_manifest_invalid",
                "schema is %r, not %r" % (document.get("schema"), SCHEMA))
    sprint = document.get("sprint")
    if not isinstance(sprint, str) or not sprint:
        _refuse("sprint_manifest_invalid", "sprint is not a name")
    if folder is not None and sprint != folder:
        _refuse("sprint_manifest_invalid",
                "the document says sprint %r and lives in %r" % (sprint, folder))
    base = document.get("base")
    if not isinstance(base, str) or not HEX40.match(base):
        _refuse("sprint_manifest_invalid", "base is not a 40-hex commit")
    outputs = document.get("outputs")
    if not isinstance(outputs, list) or not outputs or not all(_relative(one)
                                                              for one in outputs):
        _refuse("sprint_manifest_invalid",
                "outputs is not a non-empty list of paths under the outputs folder")
    if len(set(outputs)) != len(outputs):
        _refuse("sprint_manifest_invalid", "outputs names a path twice")
    generators = document.get("generators")
    if not isinstance(generators, list) or not generators:
        _refuse("sprint_manifest_invalid", "generators is not a non-empty list")
    for one in generators:
        if not isinstance(one, dict) or not _relative(one.get("path")) \
                or not isinstance(one.get("sha256"), str) \
                or not HEX64.match(one["sha256"]):
            _refuse("sprint_manifest_invalid",
                    "a generator is not {path, sha256}")
    if document.get("manifest") != TREE_MANIFEST:
        _refuse("sprint_manifest_invalid",
                "manifest is %r; both arms read %s"
                % (document.get("manifest"), TREE_MANIFEST))

    # the two halves a tree can answer: the base, and what the sprint will measure
    named = list(NAMED)
    if repository(repo):
        code, _out = _git(repo, ["cat-file", "-e", base + "^{commit}"])
        if code != 0:
            _refuse("sprint_manifest_base",
                    "%s is not a commit of %s" % (base, repo))
        target = head or "HEAD"
        code, _out = _git(repo, ["merge-base", "--is-ancestor", base, target])
        if code != 0:
            _refuse("sprint_manifest_base",
                    "%s is not an ancestor of %s" % (base, target))
    else:
        named.append("the base %s: %s is not a git tree, so its commits cannot be "
                     "read here" % (base, repo))

    theirs = _tree_outputs(repo, head)
    if sorted(outputs) != sorted(theirs):
        _refuse("sprint_manifest_outputs",
                "the sprint names %s; %s names %s"
                % (sorted(outputs), TREE_MANIFEST, sorted(theirs)))

    for one in generators:
        data = blob(repo, head, one["path"], code="sprint_manifest_generator")
        found = _sha256(data)
        if found != one["sha256"]:
            _refuse("sprint_manifest_generator",
                    "%s is %s at this tree; the manifest binds %s"
                    % (one["path"], found[:12], one["sha256"][:12]))
        named.append("%s bound by digest %s" % (one["path"], found[:12]))
    return named, None


def read(path):
    """The document at `path`; absent or not JSON is a refusal, never a traceback."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        _refuse("sprint_manifest_missing", "%s is not there" % path)
    except OSError as exc:
        _refuse("sprint_manifest_missing", "%s: %s" % (path, type(exc).__name__))
    try:
        return json.loads(text)
    except ValueError:
        _refuse("sprint_manifest_invalid", "%s is not JSON" % path)


def _document(path):
    """`path` as a JSON object, or None — a file that is not one is no report."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _candidates(folder):
    """The files that can be this sprint's B report: its spec's, then the folder's own."""
    folder = Path(folder)
    named = []
    spec = _document(folder / "spec.json")
    if spec is not None:
        run = (spec.get("runs") or {}).get("candidate") or {}
        if isinstance(run.get("report"), str) and run["report"]:
            named.append(run["report"])
    named += [str(folder / "candidate.json"), str(folder / "report.json")]
    return named


def record_state(folder, head=None):
    """(has_record, finished_b): is a record there, and is a finished B there without it?

    The gate cannot be called before B until a collected record exists
    (`core/sprint_ab.py collect` needs the candidate's report), so ci.yml's step
    reads this instead: a missing record is accepted only while no finished B
    for `head` is named by the sprint's spec or sits in its folder.
    """
    folder = Path(folder)
    has_record = (folder / "record.json").is_file()
    finished = False
    for path in _candidates(folder):
        report = _document(path)
        if report is None or report.get("status") != "complete":
            continue
        if head and str(report.get("sha") or "") != head:
            continue
        finished = True
    return has_record, finished


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check_cmd = commands.add_parser("check", help="judge one sprint manifest")
    check_cmd.add_argument("--manifest", required=True)
    check_cmd.add_argument("--repo", default=".")
    check_cmd.add_argument("--head", default=None)
    check_cmd.add_argument("--json-out", default=None, dest="json_out")
    record_cmd = commands.add_parser(
        "record", help="is a collected record there, and a finished B without one?")
    record_cmd.add_argument("--folder", required=True)
    record_cmd.add_argument("--head", default=None)
    record_cmd.add_argument("--json-out", default=None, dest="json_out")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    if args.command == "record":
        answer = {"ok": True, "folder": args.folder, "head": args.head,
                  "record": False, "finished_b": False,
                  "refused": None, "code": None, "detail": ""}
        code = 0
        try:
            has_record, finished = record_state(args.folder, args.head)
            answer.update(record=has_record, finished_b=finished)
            if finished and not has_record:
                answer.update(ok=False, refused="b_run_without_record",
                              code="b_run_without_record",
                              detail="a finished B run is named by %s and no collected "
                                     "record is: the gate should have had one"
                                     % args.folder)
                code = 1
        except (OSError, ValueError) as exc:
            answer.update(ok=False, refused="sprint_manifest_invalid",
                          code="sprint_manifest_invalid",
                          detail="%s: %s" % (type(exc).__name__, exc))
            code = 1
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(answer, indent=2) + "\n",
                                           encoding="utf-8")
        print(json.dumps(answer, indent=2))
        return code

    answer = {"ok": False, "manifest": args.manifest, "head": args.head,
              "named": [], "refused": None, "code": None, "detail": ""}
    code = 1
    try:
        document = read(args.manifest)
        folder = Path(args.manifest).resolve().parent.name
        named, _ = check(document, args.repo, head=args.head, folder=folder)
        answer.update(ok=True, sprint=document["sprint"],
                      base=document["base"], named=named)
        code = 0
    except Refused as exc:
        answer.update(refused=exc.code, code=exc.code, detail=exc.detail)
    except (OSError, ValueError) as exc:      # a wrong shape is one refusal, never a traceback
        answer.update(refused="sprint_manifest_invalid",
                      code="sprint_manifest_invalid",
                      detail="%s: %s" % (type(exc).__name__, exc))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(answer, indent=2) + "\n",
                                       encoding="utf-8")
    print(json.dumps(answer, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
