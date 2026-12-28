#!/usr/bin/env python3
"""quarantine — a same-tree flip quarantines the gate, and nothing undecided passes.

CTL-5 (5 #10, 5.1 Sprint 2026-12 row; plan R24). The answer to a run history is
`ok` only when every row is a **complete, consistent, decided pass**; everything
else is a refusal with its own code, and "quarantined", "undecided" and "failed"
are three different answers, each with a non-zero exit.

| red | green | trees | answer |
|---|---|---|---|
| failed | passed | equal | a flip: quarantine, or the `serial` path below |
| failed | passed | different | `repaired_on_another_tree` — allow (the fix landed) |
| failed | failed | any | `both_runs_failed` — failed |
| passed | failed | any | `regression` — failed |
| passed | passed | any | `no_flip` — allow (nothing failed) |
| any | skipped/other | — | `run_outcome_unknown` (a run status this gate does not read) |

The `serial` path (a reviewed exception, R24) needs an entry with a ticket, the
commit that added it, two distinct 64-hex log digests and a reason. Then:

| serial entry / alone run | answer |
|---|---|
| no entry | quarantine `same_tree_flip` |
| entry incomplete (field, digest shape, all-zero or equal digests, commit not a sha) | quarantine `serial_entry_incomplete` |
| two entries for one test | refused `serial_entry_duplicate` |
| no alone run | **undecided** `serial_run_alone` |
| alone run reuses the red or green run id | quarantine `alone_run_not_new` |
| alone run on another commit than the entry's | quarantine `alone_run_other_commit` |

| `run_alone` is not `true` | quarantine `alone_run_not_alone` |
| alone run failed | failed `fails_alone` |
| alone run passed, marked, same commit, same tree | allow `serial_passed` |

Rows are also refused when they cannot be read consistently: the same test twice
(`duplicate_test_rows`), one sha on two trees (`run_inconsistent`), an unknown
outcome (`run_outcome_unknown`), no rows (`history_empty`). The serial list is a
gate file read through `core/gate_base.py`: missing or unreadable refuses rather
than reading as "no entries".

On the harness repository the suites already run one test after another, so the
list does not apply there: such a test is repaired. This module is the decision a
bar uses on a fixture target repo whose tests run in parallel.

Stdlib only, Python 3.10.

CLI:
  python core/quarantine.py --history history.json [--serial docs/controls/serial.json]
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-5-same-tree-flip",
    "ctl-5-retrigger-not-a-pass",
    "ctl-5-unproven-alone-run",
    "ctl-5-fails-alone",
    "ctl-5-serial-entry-incomplete",
    "ctl-5-both-runs-failed",
    "ctl-5-regression",
    "ctl-5-undecided-alone-run",
    "ctl-5-duplicate-test-rows",
)

SERIAL_PATH = "docs/controls/serial.json"
#: The serial CI leg's record (`core/serial_run.py`) is an **artifact**: a run's
#: output, never a file the branch can commit. The job names its path in
#: `BVH_SERIAL_RUN` (an artifact folder outside the checkout); the gate reads it
#: only from there, and refuses a record git tracks at the commit it judges.
ALONE_ENV = "BVH_SERIAL_RUN"
ALONE_SCHEMA = "bvh.serial.run/1"
ENTRY_FIELDS = ("test", "ticket", "commit", "logs", "reason")
OUTCOMES = ("passed", "failed")
ZERO_DIGEST = "0" * 64
SHA = re.compile(r"^[0-9a-f]{7,64}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
TICKET = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-\d+$")
ACTIONS = ("allow", "quarantine", "undecided", "failed")
TOP_CODES = {"quarantine": "quarantined", "undecided": "undecided",
             "failed": "failed"}


class QuarantineRefused(RuntimeError):
    """The decision cannot be taken from the input given."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


def _run(row, label):
    if not isinstance(row, dict):
        raise QuarantineRefused("document_shape", f"{label} must be an object")
    for name in ("run_id", "sha", "tree", "outcome"):
        if not isinstance(row.get(name), str) or not row[name]:
            raise QuarantineRefused("document_shape",
                                    f"{label}.{name} is missing or not a string")
    if row["outcome"] not in OUTCOMES:
        raise QuarantineRefused("run_outcome_unknown",
                                f"{label}.outcome {row['outcome']!r} is not one of "
                                f"{list(OUTCOMES)}")
    return dict(row)


def entry_problem(entry):
    """The first thing wrong with one serial entry, as a code, or None."""
    if not isinstance(entry, dict):
        return "serial_entry_incomplete"
    for name in ("test", "ticket", "commit", "reason"):
        if not isinstance(entry.get(name), str) or not entry[name].strip():
            return "serial_entry_incomplete"
    commit = entry["commit"]
    if not SHA.match(commit):
        return "serial_entry_incomplete"
    logs = entry.get("logs")
    if not isinstance(logs, list) or len(logs) != 2:
        return "serial_entry_incomplete"
    for digest in logs:
        if not isinstance(digest, str) or not DIGEST.match(digest):
            return "serial_entry_incomplete"
        if digest == ZERO_DIGEST:
            return "serial_entry_incomplete"
    if logs[0] == logs[1]:
        return "serial_entry_incomplete"
    if not TICKET.match(entry["ticket"]):
        return "serial_entry_incomplete"
    return None


def load_serial(path):
    """The reviewed serial list; refused, never read as empty, when unusable."""
    if not os.path.isfile(str(path)):
        raise QuarantineRefused("serial_list_unreadable",
                                f"{path} does not exist; the list is a gate file")
    source = gate_base.Source("serial", str(path), kind="json-array")
    document = gate_base.read_required([source]).value("serial")
    entries = []
    seen = set()
    for entry in document:
        problem = entry_problem(entry)
        if problem is not None:
            raise QuarantineRefused(problem,
                                    f"{entry!r} is not a complete serial entry")
        if entry["test"] in seen:
            raise QuarantineRefused("serial_entry_duplicate",
                                    f"{entry['test']!r} has two entries")
        seen.add(entry["test"])
        entries.append(dict(entry))
    return entries


def _serial_for(test, entries):
    matches = [entry for entry in entries if entry["test"] == test]
    return matches[-1] if matches else None


def alone_path(root=None):
    """The record's path as the CI job names it, or None when it names none.

    Never a path in the checkout by default: a record inside the tree is a file
    the branch can commit, and a committed record would decide its own flip. The
    job sets `BVH_SERIAL_RUN` to the artifact's own path; with none named there
    is no record, and a serial entry stays undecided.

    The setting is the process environment and nothing else, so the tested code
    running inside the same job can set it for any gate it starts — the same act
    as the job's own `env:` block; a child process cannot change the job's own
    environment, and what remains is the workflow file that runs the job (a T3
    file, CTL-3) and any test it runs (60).
    """
    named = str(os.environ.get(ALONE_ENV) or "").strip()
    if not named:
        return None
    path = Path(named)
    if path.is_absolute():
        return str(path)
    return str((Path(root) if root is not None
                else Path(_HERE).parent) / path)


def _real(path):
    """A path's real spelling: junctions resolved, letter case normalised."""
    return Path(os.path.normcase(os.path.realpath(str(path))))


def _under(real, base):
    text, root = str(real), str(base)
    return text == root or text.startswith(root + os.sep)


def git_dir_of(repo):
    """The git directories git names for this folder, real; [] when it names none.

    61 (2a): a linked worktree's own admin dir is `.git/worktrees/<name>`; the
    COMMON dir (`.git/`) and every sibling worktree's admin dir are not under
    it, so both are returned: a record inside any of them is inside.
    """
    dirs = []
    for option in ("--absolute-git-dir", "--git-common-dir"):
        try:
            done = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", option],
                capture_output=True, text=True, timeout=60)
        except OSError:
            return []
        if done.returncode != 0 or not done.stdout.strip():
            return []
        value = done.stdout.strip()
        dirs.append(_real(Path(value) if os.path.isabs(value)
                          else Path(repo) / value))
    return dirs


def outside_repository(repo, path):
    """True when `path`'s real self lies OUTSIDE `repo` and its git directory.

    The rule is about paths only, so no git question is left (60): the real path
    — junctions resolved, letter case normalised — is compared with the real
    repository folder and the git directory git names for it. Inside either is
    False; a path that cannot be decided (git answers nothing, a realpath that
    fails) is None, which the caller refuses by name: a record the branch can
    carry under any spelling is never a CI run.
    """
    try:
        real, real_repo = _real(path), _real(repo)
    except (OSError, ValueError):
        return None
    if _under(real, real_repo):
        return False
    git_dirs = git_dir_of(repo)
    if not git_dirs:
        return None
    # 61 (2a): the worktree's own admin dir AND the common dir, which is where a
    # linked worktree's siblings live
    return not any(_under(real, one) for one in git_dirs)


def load_alone(path, repo=None, head=None, list_path=None):
    """The serial job's record: test -> the row its alone run states.

    A gate file, read the way the list is: an unreadable or wrongly shaped one is
    refused by name, never read as "no run", which would leave a flip undecided
    for ever while the CI leg that answers it is red. A record the branch itself
    carries (git tracks it at the judged commit) is refused -- it would decide
    its own flip. What the record says it was made on is compared with what is
    being judged: the run's head and the serial list's own digest.
    """
    if repo is not None:
        outside = outside_repository(repo, path)
        if outside is False:
            raise QuarantineRefused(
                "serial_run_tracked",
                "%s lies inside %s (or its git directory); no record was read: "
                "a record the branch can carry is not a CI run"
                % (path, repo))
        if outside is None:
            raise QuarantineRefused(
                "serial_run_undecided",
                "%s cannot be decided to lie outside %s: no real path or no git "
                "directory to compare with" % (path, repo))
    try:
        document = gate_base.read_json_file(str(path), kind="json-object",
                                            name="serial_run")
    except gate_base.InputRefused as exc:
        raise QuarantineRefused("serial_run_unreadable", str(exc)) from None
    if not isinstance(document, dict) or document.get("schema") != ALONE_SCHEMA:
        raise QuarantineRefused("serial_run_unreadable",
                                "the record is not a %s document" % ALONE_SCHEMA)
    runs = document.get("runs")
    if not isinstance(runs, dict):
        raise QuarantineRefused("serial_run_unreadable",
                                "the record states no runs")
    for name, row in runs.items():
        if not isinstance(name, str) or not isinstance(row, dict):
            raise QuarantineRefused("serial_run_unreadable",
                                    "a run row is not an object")
    made_on = str((document.get("repo") or {}).get("head") or "")
    listed = str((document.get("list") or {}).get("sha256") or "")
    if head is not None and made_on != head:
        raise QuarantineRefused(
            "serial_run_other_head",
            "the record was made on %s, this judges %s"
            % (made_on[:12] or "no head", str(head)[:12]))
    if list_path is not None:
        try:
            want = hashlib.sha256(Path(list_path).read_bytes()).hexdigest()
        except OSError:
            raise QuarantineRefused(
                "serial_run_unreadable",
                "the serial list at %s cannot be read to compare it"
                % list_path) from None
        if listed != want:
            raise QuarantineRefused(
                "serial_run_other_list",
                "the record names list %s, this judges %s"
                % (listed[:12] or "no list", want[:12]))
    return dict(runs)


def decide(test, red, green, alone=None, serial_entries=()):
    """One test's verdict from its red run, its green run and the list."""
    if red["sha"] == green["sha"] and red["tree"] != green["tree"]:
        return {"test": test, "action": "failed", "code": "run_inconsistent",
                "detail": "two trees for one commit; the history cannot be read"}
    if red["outcome"] == "failed" and green["outcome"] == "failed":
        return {"test": test, "action": "failed", "code": "both_runs_failed",
                "detail": f"{test} failed twice"}
    if red["outcome"] == "passed" and green["outcome"] == "failed":
        return {"test": test, "action": "failed", "code": "regression",
                "detail": f"{test} passed and then failed"}
    if red["outcome"] == "passed" and green["outcome"] == "passed":
        return {"test": test, "action": "allow", "code": "no_flip",
                "detail": "nothing failed"}
    if red["tree"] != green["tree"]:
        return {"test": test, "action": "allow",
                "code": "repaired_on_another_tree",
                "detail": f"failed on {red['tree']}, passed on {green['tree']}"}
    entry = _serial_for(test, serial_entries)
    if red["sha"] == green["sha"] and red["run_id"] != green["run_id"] and entry is None:
        return {"test": test, "action": "quarantine",
                "code": "retrigger_not_a_pass",
                "detail": f"run {green['run_id']} repeats run {red['run_id']} on "
                          f"tree {red['tree']}"}
    if entry is None:
        return {"test": test, "action": "quarantine", "code": "same_tree_flip",
                "detail": f"{test} failed and passed on tree {red['tree']}"}
    if alone is None:
        return {"test": test, "action": "undecided", "code": "serial_run_alone",
                "ticket": entry["ticket"],
                "detail": f"{test} is on the serial list; run it alone"}
    if alone["run_id"] in (red["run_id"], green["run_id"]):
        return {"test": test, "action": "quarantine", "code": "alone_run_not_new",
                "ticket": entry["ticket"],
                "detail": "the alone-run is one of the two runs it must decide"}
    if alone["sha"] != entry["commit"]:
        return {"test": test, "action": "quarantine",
                "code": "alone_run_other_commit", "ticket": entry["ticket"],
                "detail": f"the alone-run is on {alone['sha']}, the entry names "
                          f"{entry['commit']}"}
    # No tree comparison against the red run here: the alone run is made on the
    # commit that carries the serial entry, whose tree includes that file and can
    # never equal the red run's tree. The commit identity carries the tree.
    if alone.get("run_alone") is not True:
        return {"test": test, "action": "quarantine",
                "code": "alone_run_not_alone", "ticket": entry["ticket"],
                "detail": "the run does not say it ran alone"}
    if alone["outcome"] == "failed":
        return {"test": test, "action": "failed", "code": "fails_alone",
                "ticket": entry["ticket"],
                "detail": f"{test} also fails alone, so the first run was right"}
    return {"test": test, "action": "allow", "code": "serial_passed",
            "ticket": entry["ticket"],
            "detail": f"{test} passed alone; the red run stays red"}


def evaluate(document, serial_entries=(), alone_runs=None):
    """Every test in one history document, plus the gate's answer.

    `alone_runs` is the serial job's record (test -> its own run row): a history
    row that states no `alone` takes the one CI made for it, so the rule is
    decided by the run the plan asks for rather than left undecided for ever.
    """
    if not isinstance(document, dict) or not isinstance(document.get("tests"), list):
        raise QuarantineRefused("document_shape",
                                "a history is an object with a tests array")
    if not document["tests"]:
        raise QuarantineRefused("history_empty", "the history names no test")
    alone_runs = alone_runs or {}
    verdicts = []
    seen = set()
    for row in document["tests"]:
        if not isinstance(row, dict) or not isinstance(row.get("test"), str):
            raise QuarantineRefused("document_shape", "a test row names no test")
        if row["test"] in seen:
            raise QuarantineRefused("duplicate_test_rows",
                                    f"{row['test']!r} appears twice")
        seen.add(row["test"])
        red = _run(row.get("red"), f"{row['test']}.red")
        green = _run(row.get("green"), f"{row['test']}.green")
        stated = row.get("alone") or alone_runs.get(row["test"])
        alone = _run(stated, f"{row['test']}.alone") if stated else None
        verdicts.append(decide(row["test"], red, green, alone=alone,
                               serial_entries=serial_entries))
    counts = {action: len([v for v in verdicts if v["action"] == action])
              for action in ACTIONS}
    blocking = [v for v in verdicts if v["action"] != "allow"]
    code = TOP_CODES[blocking[0]["action"]] if blocking else None
    return {"ok": not blocking, "code": code,
            "counts": counts, "verdicts": verdicts}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Decide same-tree flips.")
    parser.add_argument("--history", required=True)
    parser.add_argument("--serial", default=SERIAL_PATH)
    parser.add_argument("--alone", default=None,
                        help="the serial job's record (default: the path the CI "
                             "job names in %s)" % ALONE_ENV)
    parser.add_argument("--head", default=None,
                        help="the commit under judgement (default: the root's "
                             "HEAD); the record must have been made on it")
    parser.add_argument("--root", default=os.path.join(_HERE, os.pardir))
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    root = os.path.abspath(args.root)
    try:
        history = gate_base.read_json_file(args.history, kind="json-object",
                                           name="history")
        serial_path = args.serial if os.path.isabs(args.serial) else os.path.join(
            root, *args.serial.split("/"))
        record_path = None
        if args.alone:
            record_path = (args.alone if os.path.isabs(args.alone)
                           else os.path.join(root, *args.alone.split("/")))
        else:
            record_path = alone_path(root)
        runs = {}
        if record_path is not None and (args.alone or os.path.isfile(record_path)):
            judged = args.head or _head_of(root)
            if not judged:
                raise QuarantineRefused(
                    "serial_run_unbound",
                    "the commit under judgement is unknown, so no record can be "
                    "bound to it: name it with --head")
            runs = load_alone(record_path, repo=root, head=judged,
                              list_path=serial_path)
        report = evaluate(history, load_serial(serial_path), alone_runs=runs)
    except (QuarantineRefused, gate_base.InputRefused) as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": getattr(exc, "detail", str(exc)),
                          "counts": getattr(exc, "counts", {})}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def _head_of(root):
    """The root checkout's HEAD, or "" when git cannot answer."""
    try:
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                              capture_output=True, timeout=60)
    except OSError:
        return ""
    if done.returncode:
        return ""
    return done.stdout.decode("utf-8", "replace").strip()


if __name__ == "__main__":
    sys.exit(main())
