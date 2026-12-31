#!/usr/bin/env python3
"""build_calibration — the CTL-6 calibration record, measured before it is written.

CTL-6 (5 #49, R9): only an owner-ruled, calibrated gate blocks. A blocking gate
is calibrated only after it has rejected every artifact the platform's own
validator rejected and accepted the ones it accepted. This script holds the one
corpus of made-up artifacts (`docs/controls/calibration-corpus/`), runs the
**shipped check** of each gate over every case, and writes the record
`docs/controls/calibration.json` that `core/gate_calibration.py` reads and
`core/control_registry.py --check` refuses on.

  * The platform's verdict is a **recorded answer** in `cases.json`, with its
    source beside it. This repository makes no live call, so the platform column
    is what a live run would replace; `docs/steps/S11f-B.md` names the command
    and the case list for that run. Nothing here claims the live answer.
  * The local verdict is **measured now**: the gate is executed, not described.
    A case whose measured verdict differs from the `local_expected` fixed in the
    corpus is a refusal (`calibration_input_drift`) — the corpus and the gate
    have parted, and a record built over them would say nothing.
  * The gate's digest is `core/gate_calibration.py::_gate_digest`, the one
    function that binds a record to a gate's bytes (CRLF folded to LF), so this
    script and the checker cannot disagree about what "the gate changed" means.

A gate the corpus marks advisory (a reviewer whose verdict is a model's
judgement) is recorded with its reason and calibrates nothing: it blocks nothing.

Stdlib only, Python 3.10.

CLI:
  python scripts/build_calibration.py [--out <record.json>]
Exit status: 0 the record is written, 1 refused (nothing is written).
"""
import argparse
import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
for _path in (_CORE, os.path.join(_REPO, "packages", "arguspilot")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gate_base  # noqa: E402
import gate_calibration  # noqa: E402

CASES_PATH = "docs/controls/calibration-corpus/cases.json"
RECORD_PATH = "docs/controls/calibration.json"
SCHEMA = "bvh.calibration.cases/1"
VERDICTS = ("accepted", "rejected")
GATE_FIELDS = ("blocking", "file")


class Refused(RuntimeError):
    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _read(path):
    source = gate_base.Source("cases", path, kind="json-object")
    document = gate_base.read_required([source]).value("cases")
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise Refused("calibration_input_unreadable",
                      "%s is not a %s document" % (CASES_PATH, SCHEMA))
    gates = document.get("gates")
    cases = document.get("cases")
    if not isinstance(gates, dict) or not gates:
        raise Refused("calibration_input_unreadable",
                      "the corpus names no gate")
    if not isinstance(cases, list) or not cases:
        raise Refused("calibration_input_unreadable",
                      "the corpus holds no case")
    for name, gate in gates.items():
        if not isinstance(name, str) or not isinstance(gate, dict):
            raise Refused("calibration_input_unreadable",
                          "a gate entry is not an object")
        for field in GATE_FIELDS:
            if field not in gate:
                raise Refused("calibration_input_unreadable",
                              "%s names no %s" % (name, field))
        if not isinstance(gate["blocking"], bool) or \
                not isinstance(gate["file"], str) or not gate["file"]:
            raise Refused("calibration_input_unreadable",
                          "%s: blocking is a boolean and file a path" % name)
        if not gate["blocking"] and not str(gate.get("reason") or "").strip():
            raise Refused("calibration_input_unreadable",
                          "%s is advisory and names no reason" % name)
    seen = set()
    for case in cases:
        if not isinstance(case, dict):
            raise Refused("calibration_input_unreadable", "a case is not an object")
        for field in ("id", "gate", "file", "platform", "local_expected", "source"):
            if not isinstance(case.get(field), str) or not case[field].strip():
                raise Refused("calibration_input_unreadable",
                              "a case names no %s" % field)
        if case["id"] in seen:
            raise Refused("calibration_input_unreadable",
                          "two cases share the id %r" % case["id"])
        seen.add(case["id"])
        if case["gate"] not in gates:
            raise Refused("calibration_input_unreadable",
                          "%s names the gate %r, which the corpus does not state"
                          % (case["id"], case["gate"]))
        if case["platform"] not in VERDICTS or \
                case["local_expected"] not in VERDICTS:
            raise Refused("calibration_input_unreadable",
                          "%s: a verdict outside %s" % (case["id"], list(VERDICTS)))
        if not gates[case["gate"]]["blocking"]:
            raise Refused("calibration_input_unreadable",
                          "%s is a sample of the advisory gate %r; an advisory "
                          "gate calibrates nothing"
                          % (case["id"], case["gate"]))
    return gates, cases


def _scan_verdict(policy, body):
    """The shipped outbound scanner's answer on one body, as a verdict word."""
    return gate_calibration.measured_verdict(
        "outbound-scan", body, {"policy": policy})


def measure(gates, cases, root):
    """The record's samples, with the local verdict measured and compared."""
    samples = {name: [] for name in gates}
    cases_path = os.path.join(root, *CASES_PATH.split("/"))
    folder = os.path.dirname(cases_path)
    with open(cases_path, "rb") as handle:
        raw = handle.read()
    try:
        # L-2: the one digest, over the corpus's text and every case body
        corpus_digest = gate_calibration.corpus_digest(raw, cases, folder)
    except gate_calibration.GateRefused as exc:
        raise Refused(exc.code, exc.detail) from None
    for case in cases:
        gate = gates[case["gate"]]
        try:
            body_path = gate_calibration.case_path(folder, case["file"])
        except gate_calibration.GateRefused as exc:
            raise Refused(exc.code, exc.detail) from None
        try:
            with open(body_path, "r", encoding="utf-8", newline="") as handle:
                body = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise Refused("calibration_input_unreadable",
                          "%s cannot be read: %s" % (case["file"],
                                                     type(exc).__name__)) from None
        try:
            # one function answers "what does the gate say" (r49): the checker
            # measures with the same one, so a record cannot be typed past it
            local = gate_calibration.measured_verdict(case["gate"], body, gate)
        except gate_calibration.GateRefused as exc:
            raise Refused(exc.code, exc.detail) from None
        if local != case["local_expected"]:
            raise Refused("calibration_input_drift",
                          "%s: the corpus fixes the local verdict %r; the shipped "
                          "check answers %r"
                          % (case["id"], case["local_expected"], local))
        samples[case["gate"]].append({
            "artifact_id": case["id"],
            "platform": case["platform"],
            "local": local,
            "source": case["source"],
        })
    records = []
    for name in sorted(gates):
        gate = gates[name]
        gate_file = os.path.join(root, *gate["file"].split("/"))
        record = {"gate": name, "blocking": gate["blocking"],
                  "samples": samples[name], "gate_file": gate["file"],
                  "gate_digest": gate_calibration._gate_digest(gate_file),
                  "corpus": CASES_PATH, "corpus_sha256": corpus_digest}
        if not gate["blocking"]:
            record["reason"] = gate["reason"]
        records.append(record)
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Measure the CTL-6 calibration corpus and write the record.")
    parser.add_argument("--root", default=_REPO,
                        help="the repository whose corpus and gates are measured")
    parser.add_argument("--out", default=None,
                        help="where the record is written (default: %s)" % RECORD_PATH)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    root = os.path.abspath(args.root)
    out = os.path.abspath(args.out or os.path.join(root, *RECORD_PATH.split("/")))
    report = {"ok": False, "code": None, "detail": "", "out": out,
              "gates": [], "samples": 0}
    try:
        cases_path = os.path.join(root, *CASES_PATH.split("/"))
        gates, cases = _read(cases_path)
        records = measure(gates, cases, root)
        # The record is judged by the same function the checker uses, over the
        # tree it will be read in, before it is written: a record this script
        # writes is one the check accepts.
        verdict = gate_calibration.evaluate_all(records, base_dir=root)
        if not verdict["ok"]:
            raise Refused(verdict["code"] or "gate_uncalibrated", verdict["detail"])
        text = json.dumps(records, indent=2, sort_keys=True) + "\n"
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            temporary = out + ".tmp"
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            os.replace(temporary, out)
        except OSError as exc:
            raise Refused("calibration_output_unwritable",
                          "%s: %s: %s" % (out, type(exc).__name__, exc)) from None
    except (Refused, gate_base.InputRefused) as exc:
        report.update(code=getattr(exc, "code", "calibration_input_unreadable"),
                      detail=getattr(exc, "detail", None) or str(exc))
        print(json.dumps(report, indent=2))
        return 1
    report.update(ok=True, samples=sum(len(one["samples"]) for one in records),
                  gates=[{"gate": one["gate"], "blocking": one["blocking"],
                          "samples": len(one["samples"])} for one in records])
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
