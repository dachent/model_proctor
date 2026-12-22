#!/usr/bin/env python3
"""quarantine — a same-tree flip quarantines the gate, and one exception is reviewed.

CTL-5 (5 #10, 5.1 Sprint 2026-12 row; plan R24). Lesson #10: a flaky or
mis-scoped blocking gate was retried to green, ~17.3 h lost. The rule:

  * a test that **fails and then passes on the same tree** is not a pass. The
    gate is **quarantined**, and a re-trigger cannot satisfy it: a second run of
    the same commit on the same tree is the same flip, and it is named
    `retrigger_not_a_pass`;
  * **one exception, reviewed:** a test that fails under load and passes alone is
    added to the `serial` list **by a commit**, and each entry names its ticket
    and both logs (the two log digests). The line then runs alone, after the
    others, and decides there: passing alone is `serial_passed` (the red run
    stays red, the new commit gets its own run, the gate is not quarantined);
  * a test that **also fails alone is a failure** (`fails_alone`), and a test in
    the serial list whose alone-run is not marked as run alone is not evidence
    (`serial_passed_unproven`);
  * an entry without its ticket or its two logs is `serial_entry_incomplete` —
    the exception cannot be claimed by editing a list;
  * a different tree is not a flip: `different_tree`, and nothing is quarantined.

On the harness repository the suites already run one test after another, in
`ci.yml` and in the pinned check, so the list does not apply there: such a test
is repaired. This module is the decision the bar uses on a fixture target repo
whose tests run in parallel (the plan's R24 case).

The serial list is a gate file (`docs/controls/serial.json`), read through
`core/gate_base.py`: missing, empty-by-accident or unreadable refuses rather
than reading as "no entries".

Stdlib only, Python 3.10.

CLI:
  python core/quarantine.py --history history.json [--serial docs/controls/serial.json]
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-5-same-tree-flip",
    "ctl-5-retrigger-not-a-pass",
    "ctl-5-unproven-alone-run",
    "ctl-5-fails-alone",
    "ctl-5-serial-entry-incomplete",
)

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402

SERIAL_PATH = "docs/controls/serial.json"
ENTRY_FIELDS = ("test", "ticket", "commit", "logs", "reason")
OUTCOMES = ("passed", "failed")
ACTIONS = ("allow", "quarantine", "serial_run_alone", "serial_passed", "fail")
LOG_DIGEST = 64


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
        raise QuarantineRefused("document_shape",
                                f"{label}.outcome {row['outcome']!r} is not one of "
                                f"{list(OUTCOMES)}")
    return dict(row)


def entry_problem(entry):
    """The first thing wrong with one serial entry, as a code, or None."""
    if not isinstance(entry, dict):
        return "serial_entry_incomplete"
    if any(not isinstance(entry.get(name), str) or not entry[name]
           for name in ENTRY_FIELDS if name != "logs"):
        return "serial_entry_incomplete"
    logs = entry.get("logs")
    if not isinstance(logs, list) or len(logs) != 2:
        return "serial_entry_incomplete"
    for digest in logs:
        if not isinstance(digest, str) or len(digest) != LOG_DIGEST:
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
    for entry in document:
        problem = entry_problem(entry)
        if problem is not None:
            raise QuarantineRefused(problem, f"{entry!r} names no ticket or logs")
        entries.append(dict(entry))
    return entries


def _serial_for(test, entries):
    matches = [entry for entry in entries if entry["test"] == test]
    return matches[-1] if matches else None


def decide(test, red, green, alone=None, serial_entries=()):
    """One test's verdict from its red run, its green run and the list."""
    if red["outcome"] != "failed":
        return {"test": test, "action": "allow", "code": "red_run_not_failed",
                "detail": "the first run is not a failure"}
    if green["outcome"] != "passed":
        return {"test": test, "action": "allow", "code": "not_a_flip",
                "detail": "the second run did not pass"}
    if red["tree"] != green["tree"]:
        return {"test": test, "action": "allow", "code": "different_tree",
                "detail": "the two runs are not on one tree"}
    entry = _serial_for(test, serial_entries)
    if red["sha"] == green["sha"] and red["run_id"] != green["run_id"] and entry is None:
        return {"test": test, "action": "quarantine", "code": "retrigger_not_a_pass",
                "detail": f"run {green['run_id']} repeats run {red['run_id']} on "
                          f"tree {red['tree']}"}
    if entry is None:
        return {"test": test, "action": "quarantine", "code": "same_tree_flip",
                "detail": f"{test} failed and passed on tree {red['tree']}"}
    if alone is None:
        return {"test": test, "action": "serial_run_alone",
                "code": "serial_run_alone", "ticket": entry["ticket"],
                "detail": f"{test} is on the serial list; run it alone"}
    if alone["tree"] != red["tree"]:
        return {"test": test, "action": "quarantine",
                "code": "serial_passed_unproven", "ticket": entry["ticket"],
                "detail": "the alone-run is on another tree"}
    if alone["outcome"] == "failed":
        return {"test": test, "action": "fail", "code": "fails_alone",
                "ticket": entry["ticket"],
                "detail": f"{test} also fails alone, so the first run was right"}
    if not alone.get("run_alone"):
        return {"test": test, "action": "quarantine",
                "code": "serial_passed_unproven", "ticket": entry["ticket"],
                "detail": "the passing run does not say it ran alone"}
    return {"test": test, "action": "serial_passed", "code": "serial_passed",
            "ticket": entry["ticket"],
            "detail": f"{test} passed alone; the red run stays red"}


def evaluate(document, serial_entries=()):
    """Every test in one history document, plus the gate's answer."""
    if not isinstance(document, dict) or not isinstance(document.get("tests"), list):
        raise QuarantineRefused("document_shape",
                                "a history is an object with a tests array")
    if not document["tests"]:
        raise QuarantineRefused("document_shape", "the history has no tests")
    verdicts = []
    for row in document["tests"]:
        if not isinstance(row, dict) or not isinstance(row.get("test"), str):
            raise QuarantineRefused("document_shape", "a test row names no test")
        red = _run(row.get("red"), f"{row['test']}.red")
        green = _run(row.get("green"), f"{row['test']}.green")
        alone = _run(row["alone"], f"{row['test']}.alone") if row.get("alone") else None
        verdicts.append(decide(row["test"], red, green, alone=alone,
                               serial_entries=serial_entries))
    quarantined = [v for v in verdicts if v["action"] in ("quarantine", "fail")]
    code = quarantined[0]["code"] if quarantined else None
    return {"ok": not quarantined, "code": code,
            "quarantined": len([v for v in verdicts if v["action"] == "quarantine"]),
            "failed": len([v for v in verdicts if v["action"] == "fail"]),
            "pending_serial": len([v for v in verdicts
                                   if v["action"] == "serial_run_alone"]),
            "verdicts": verdicts}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Decide same-tree flips.")
    parser.add_argument("--history", required=True)
    parser.add_argument("--serial", default=SERIAL_PATH)
    parser.add_argument("--root", default=os.path.join(_HERE, os.pardir))
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        history = gate_base.read_json_file(args.history, kind="json-object",
                                           name="history")
        serial_path = args.serial if os.path.isabs(args.serial) else os.path.join(
            os.path.abspath(args.root), *args.serial.split("/"))
        report = evaluate(history, load_serial(serial_path))
    except (QuarantineRefused, gate_base.InputRefused) as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": getattr(exc, "detail", str(exc)),
                          "counts": getattr(exc, "counts", {})}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
