#!/usr/bin/env python3
"""gate_calibration — only an owner-ruled, calibrated gate may block (CTL-6).

Lesson #49 (5 #49; the R9 engineering-review row OM1-11): gates were
miscalibrated or invented by the lead, ~22.45 h lost. The rule this module
enforces is the one the plan states for a local check of an external platform's
artifact:

  * a blocking gate needs a **calibration record**: the samples the platform's
    own validator judged, and what this local check said about each;
  * it is calibrated only when **it rejects every sample the platform rejected**
    (`calibration_missed_rejection` otherwise — the OM1-11 shape: a local
    validator that passes a platform-rejected fixture is *not* calibrated) **and
    the platform accepted an artifact it passes** (`calibration_no_agreement`
    otherwise, so a check that rejects everything cannot be "calibrated");
  * a gate with no record is `gate_uncalibrated` and `require_blocking` refuses
    it; a record that merely *claims* to be calibrated, with no samples, is
    `calibration_claim_without_evidence`;
  * an advisory (non-blocking) gate needs no record; it is reported as
    `gate_advisory` and blocks nothing.

A verdict word that is neither `accepted` nor `rejected` is
`calibration_bad_verdict` — a sample that cannot be read is not an agreement.

Stdlib only, Python 3.10.

CLI:
  python core/gate_calibration.py --record calibration.json
"""
# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-6-uncalibrated-gate",
    "ctl-6-local-passes-platform-rejected",
    "ctl-6-no-agreed-sample",
    "ctl-6-claim-without-evidence",
)

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402

VERDICTS = ("accepted", "rejected")
RECORD_FIELDS = ("gate", "blocking", "samples")
SAMPLE_FIELDS = ("artifact_id", "platform", "local")


class GateRefused(RuntimeError):
    """A blocking gate the harness refuses to trust."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


def evaluate(record):
    """One gate's calibration verdict, with the counts that justify it."""
    if not isinstance(record, dict):
        raise GateRefused("calibration_bad_verdict", "a record must be an object")
    missing = [name for name in RECORD_FIELDS if name not in record]
    if missing:
        raise GateRefused("calibration_bad_verdict",
                          f"record is missing {missing}")
    gate = record["gate"]
    if not isinstance(gate, str) or not gate:
        raise GateRefused("calibration_bad_verdict", "a record names its gate")
    blocking = record["blocking"]
    samples = record["samples"]
    if not isinstance(blocking, bool):
        raise GateRefused("calibration_bad_verdict",
                          f"{gate}: blocking must be true or false")
    if not isinstance(samples, list):
        raise GateRefused("calibration_bad_verdict",
                          f"{gate}: samples must be an array")
    counts = {"samples": len(samples), "agreed_accepted": 0,
              "agreed_rejected": 0, "missed": 0}
    verdicts = []
    for sample in samples:
        if not isinstance(sample, dict) or any(
                name not in sample for name in SAMPLE_FIELDS):
            raise GateRefused("calibration_bad_verdict",
                              f"{gate}: a sample names artifact_id, platform and local")
        if sample["platform"] not in VERDICTS or sample["local"] not in VERDICTS:
            raise GateRefused("calibration_bad_verdict",
                              f"{gate}: {sample!r} carries a verdict outside "
                              f"{list(VERDICTS)}")
        verdicts.append(dict(sample))
        if sample["platform"] == "rejected" and sample["local"] == "accepted":
            counts["missed"] += 1
        elif sample["platform"] == "accepted" and sample["local"] == "accepted":
            counts["agreed_accepted"] += 1
        elif sample["platform"] == "rejected" and sample["local"] == "rejected":
            counts["agreed_rejected"] += 1
    if not blocking:
        return {"gate": gate, "blocking": False, "calibrated": False,
                "code": "gate_advisory", "detail": "an advisory gate blocks nothing",
                "counts": counts}
    if not samples:
        code = ("calibration_claim_without_evidence" if record.get("calibrated")
                else "gate_uncalibrated")
        return {"gate": gate, "blocking": True, "calibrated": False, "code": code,
                "detail": "a blocking gate needs a calibration record with samples",
                "counts": counts}
    if counts["missed"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_missed_rejection",
                "detail": f"the local check passed {counts['missed']} sample(s) the "
                          f"platform rejected", "counts": counts}
    if not counts["agreed_accepted"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_no_agreement",
                "detail": "no sample the platform accepted is also accepted locally, "
                          "so a check that rejects everything would pass",
                "counts": counts}
    return {"gate": gate, "blocking": True, "calibrated": True, "code": None,
            "detail": "", "counts": counts}


def require_blocking(record):
    """True when a blocking gate may block; raises GateRefused otherwise."""
    verdict = evaluate(record)
    if verdict["blocking"] and not verdict["calibrated"]:
        raise GateRefused(verdict["code"], verdict["detail"])
    return verdict["calibrated"]


def load(path):
    """Every record in one file, read through the gate base."""
    document = gate_base.read_json_file(path, kind="json-array", name="records")
    records = []
    for record in document:
        evaluate(record)
        records.append(dict(record))
    return records


def evaluate_all(records):
    verdicts = [evaluate(record) for record in records]
    blocking = [verdict for verdict in verdicts if verdict["blocking"]]
    bad = [verdict for verdict in blocking if not verdict["calibrated"]]
    return {"ok": not bad, "code": bad[0]["code"] if bad else None,
            "blocking": len(blocking), "advisory": len(verdicts) - len(blocking),
            "calibrated": len([v for v in blocking if v["calibrated"]]),
            "verdicts": verdicts}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check gate calibration records.")
    parser.add_argument("--record", required=True)
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        report = evaluate_all(load(args.record))
    except (GateRefused, gate_base.InputRefused) as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": getattr(exc, "detail", str(exc)),
                          "counts": getattr(exc, "counts", {})}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
