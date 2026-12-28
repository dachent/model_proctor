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
import json
import os
import re
import sys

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
#: The record the serial CI leg writes (`core/serial_run.py`): one alone run per
#: test, on the commit the entry names. Read when it exists; a missing one is
#: "no run yet" (undecided), a broken one is refused by name.
ALONE_PATH = "docs/controls/serial-run.json"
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


def load_alone(path):
    """The serial job's record: test -> the row its alone run states.

    A gate file, read the way the list is: an unreadable or wrongly shaped one is
    refused by name, never read as "no run", which would leave a flip undecided
    for ever while the CI leg that answers it is red.
    """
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
                        help="the serial job's record (default: %s, read when it "
                             "exists)" % ALONE_PATH)
    parser.add_argument("--root", default=os.path.join(_HERE, os.pardir))
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    root = os.path.abspath(args.root)
    try:
        history = gate_base.read_json_file(args.history, kind="json-object",
                                           name="history")
        serial_path = args.serial if os.path.isabs(args.serial) else os.path.join(
            root, *args.serial.split("/"))
        if args.alone:
            alone_path = (args.alone if os.path.isabs(args.alone)
                          else os.path.join(root, *args.alone.split("/")))
        else:
            alone_path = os.path.join(root, *ALONE_PATH.split("/"))
        runs = {}
        if args.alone or os.path.isfile(alone_path):
            runs = load_alone(alone_path)
        report = evaluate(history, load_serial(serial_path), alone_runs=runs)
    except (QuarantineRefused, gate_base.InputRefused) as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": getattr(exc, "detail", str(exc)),
                          "counts": getattr(exc, "counts", {})}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
