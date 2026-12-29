#!/usr/bin/env python3
"""fixture_scan — in-repo fixtures carry no tool output (STO-6 R24).

The rule: a fixture body in this repository is hand-written. A pasted tool
transcript — `<function_results>`, a `"role": "tool"` record, a `Tool output:`
line — would hand the outbound gate a tool's raw text on every tick, so it is
refused here, at the tree, before anything is dispatched.

The header list and the scan are **shipped**, not a test's helper: the tests
import this module and CI and the pre-push gate list run it as a command, so a
cut of the list fails a shipped check and not only a node.

What is read: the maximal directories that hold a tracked fixture body
(`fixtures/`, `behaviour/`, `corpus/` trees, a test tree, `evals/fixtures`,
`docs/steps`) — `roots()` — or, for a tree that is not a git repository (a
control's own fixture), the tree it is given. Two shapes are allowed in a
**corpus row** of the S-FX behaviour set (`"class": "harness_session_behaviour"`)
because that set's rows are declared shapes, not transcripts; a pasted block in
such a row, its README or anywhere else still fails.

CLI:
  python core/fixture_scan.py --repo . [--json]
  python core/fixture_scan.py --folder <a fixture tree> [--json]
Exit 0 clean, 1 a fixture carries a tool output block, 2 called wrongly.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from pathlib import PurePosixPath

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = ("sto-6-fixture-tool-output",)

#: The block headers of a pasted tool transcript, as another harness or chat
#: record writes them. Closed and named: this repository records a tool call as a
#: `tool.call` / `tool.result` event (dots, its own schema), so none of these
#: shapes belongs in a fixture.
HEADERS = (
    ("function-calls", r"<function_calls>"),
    ("function-results", r"<function_results>"),
    ("tool-use-block", r"<tool_use>"),
    ("tool-result-block", r"<tool_result>"),
    ("tool-output-block", r"<tool_output>"),
    ("chat-tool-role", r'"role"\s*:\s*"tool"'),
    ("tool-use-record", r'"type"\s*:\s*"tool_use"'),
    ("tool-result-record", r'"type"\s*:\s*"tool_result"'),
    ("tool-output-line",
     r"(?im)^[ \t]*(?:tool output|tool result|function output)[ \t]*:"),
)
#: The S-FX corpus rows' declared class, and the headers their rows may state.
CORPUS_CLASS = "harness_session_behaviour"
SHAPE_HEADERS = ("chat-tool-role", "tool-use-record", "tool-result-record")
#: The tree names whose folders hold fixture bodies.
FIXTURE_TREES = ("fixtures", "behaviour", "corpus")


def _git(repo, argv):
    try:
        return subprocess.run(["git", "-C", str(repo)] + list(argv),
                              capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None


def is_repository(repo):
    done = _git(repo, ["rev-parse", "--show-toplevel"])
    return done is not None and done.returncode == 0


def roots(repo):
    """The maximal directories that hold a tracked fixture body."""
    repo = str(repo)
    done = _git(repo, ["ls-files", "-z"])
    if done is None or done.returncode != 0:
        raise RuntimeError("git ls-files refused: %s"
                           % ((done.stderr if done is not None else "")
                              .strip()[:300] or "no git"))
    holders = set()
    for rel in done.stdout.split("\0"):
        if not rel or rel.endswith(".py"):
            continue
        parts = PurePosixPath(rel).parts
        if len(parts) <= 1:
            continue
        at = None
        for index, one in enumerate(parts[:-1]):
            if one in FIXTURE_TREES:
                at = index
                break
        if at is not None:
            holders.add(str(Path(repo).joinpath(*parts[:at + 1])))
            continue
        if "tests" in parts[:-1] or "evals" in parts[:-1] \
                or rel.startswith("docs/steps/"):
            holders.add(str(Path(repo).joinpath(*parts[:-1])))
    out = []
    for one in sorted(holders):
        if not any(Path(one).is_relative_to(Path(root)) for root in out):
            out.append(one)
    return out


def scan(folders):
    """(hits, files read): [(path, header)] over every text file under folders.

    A binary file (a NUL in its first block) is not a fixture body and is
    skipped; `__pycache__` holds compiled copies, not fixtures.
    """
    hits, seen = [], 0
    for root in folders:
        for path in sorted(Path(root).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            data = path.read_bytes()
            if b"\x00" in data[:8192]:
                continue
            seen += 1
            text = data.decode("utf-8", errors="replace")
            for name, pattern in HEADERS:
                if re.search(pattern, text):
                    hits.append((str(path), name))
    return hits, seen


def is_corpus_row(path):
    """A row of the S-FX behaviour corpus: its shapes are declared, not pasted."""
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(body, dict) and body.get("class") == CORPUS_CLASS


def kept(hits):
    """The hits that are transcripts, not a corpus row's declared shape."""
    return [(path, name) for path, name in hits
            if not path.endswith(".py")
            and not (name in SHAPE_HEADERS and is_corpus_row(path))]


def problems(folders):
    """(kept hits, files read) for the given folders."""
    hits, seen = scan(folders)
    return kept(hits), seen


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--repo", default=None,
                       help="the repository: its tracked fixture roots are read")
    where.add_argument("--folder", default=None,
                       help="one fixture tree, walked whole (a control's own)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    tree = args.repo or args.folder or "."
    try:
        folders = roots(tree) if is_repository(tree) else [str(Path(tree))]
        hits, seen = problems(folders)
    except (OSError, RuntimeError) as exc:
        document = {"ok": False, "code": "fixture_scan_unreadable",
                    "detail": "%s: %s" % (type(exc).__name__, str(exc)[:300]),
                    "hits": [], "seen": 0, "roots": []}
        if args.json:
            print(json.dumps(document, indent=2))
        else:
            print("fixture_scan: %s" % (document["detail"],))
        return 2
    document = {"ok": not hits, "code": "fixture_tool_output" if hits else None,
                "detail": ("%d fixture body carries a pasted tool transcript"
                           % len(hits)) if hits else "",
                "hits": [{"path": path, "header": name} for path, name in hits],
                "seen": seen, "roots": list(folders)}
    if not seen:
        # a check that read nothing proves nothing: an empty tree, a wrong
        # folder or a repository with no fixture body is refused, never clean
        document["ok"] = False
        document["code"] = "fixture_scan_nothing_read"
        document["detail"] = ("no file was read under %d root(s): an empty "
                              "tree proves nothing" % len(folders))
    if args.json:
        print(json.dumps(document, indent=2))
    elif not document["ok"]:
        print("fixture_scan: %s" % (document["detail"],))
    elif hits:
        for path, name in hits:
            print("%s: %s" % (path, name))
    else:
        print("fixture_scan: %d file(s) read under %d root(s); no tool output"
              % (seen, len(folders)))
    if not document["ok"]:
        return 2 if not hits else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
