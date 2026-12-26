#!/usr/bin/env python3
"""A fake council worker: reads the brief, answers the planted contradiction.

Started by `gov.worker.launch` as `<python> <this file> --workspace W --agent A
--task-file <brief> --timeout T`. It reads the brief's packet, finds the line
that negates another, writes the reply JSON to the brief's `answer_path`, and
prints the envelope the launch reads. Its behaviour is set by `mode.json` beside
the brief (the run folder), because the child's environment carries no test
flag.
"""
import json
import os
import sys

PREFIX = "It is not the case that "


def main(argv):
    task = None
    for index, one in enumerate(argv):
        if one == "--task-file" and index + 1 < len(argv):
            task = argv[index + 1]
    if task is None:
        print(json.dumps({"status": "failed", "detail": "no task file"}))
        return 2
    with open(task, encoding="utf-8") as handle:
        brief = json.load(handle)
    mode_path = os.path.join(os.path.dirname(task), "mode.json")
    mode = {"mode": "pass"}
    if os.path.isfile(mode_path):
        with open(mode_path, encoding="utf-8") as handle:
            mode = json.load(handle)
    if mode.get("mode") == "noanswer":
        print(json.dumps({"status": "completed", "child_exit_code": 0}))
        return 0
    if brief.get("call") == "chair":
        with open(brief["answer_path"], "w", encoding="utf-8") as handle:
            json.dump({"summary": "one round", "dissent": [],
                       "model": (mode.get("models") or {}).get(brief["reviewer_id"],
                                               mode.get("model", "fake-1")),
                       "route": mode.get("route", "worker")}, handle)
        print(json.dumps({"status": "completed", "child_exit_code": 0}))
        return 0
    packet = brief["packet"]
    pair = _pair(packet["lines"])
    review = {
        "reviewer_id": brief["reviewer_id"],
        "artifact_sha256": packet["artifact"]["sha256"],
        "verdict": "PASS",
        "findings": [],
        "contradiction_lines": list(pair),
        "model": (mode.get("models") or {}).get(brief["reviewer_id"],
                                               mode.get("model", "fake-1")),
        "route": mode.get("route", "worker"),
    }
    if mode.get("mode") in ("findings", "redesign"):
        review["verdict"] = "FAIL"
        review["findings"] = [{
            "id": mode.get("finding_id", "F-1"),
            "class": mode.get("class", "tests"),
            "severity": "blocker",
            "claim": {"kind": "root_cause",
                      "text": mode.get("text", "a defect in the draft"),
                      "falsifier": "run the seed and show it red"}}]
    if mode.get("mode") == "void":
        review.pop("model", None)
    with open(brief["answer_path"], "w", encoding="utf-8") as handle:
        json.dump(review, handle)
    print(json.dumps({"status": "completed", "child_exit_code": 0}))
    return 0


def _pair(entries):
    by_text = {entry["text"]: entry["n"] for entry in entries}
    for entry in entries:
        if entry["text"].startswith(PREFIX):
            wanted = entry["text"][len(PREFIX):]
            for candidate, number in by_text.items():
                if candidate.rstrip(".") == wanted.rstrip("."):
                    return sorted((entry["n"], number))
    return [1, 2]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
