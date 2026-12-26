#!/usr/bin/env python3
"""gate_calibration — only an owner-ruled, calibrated gate may block (CTL-6).

Lesson #49 (5 #49; the R9 engineering-review row OM1-11). A blocking gate blocks
only after it has **positively proven** itself against the platform's own
validator, and every part of that proof is required:

  * a record per blocking gate, with at least one sample the platform **accepted**
    and at least one it **rejected** — a record that only ever agreed on accepted
    artifacts has not been shown able to refuse (`calibration_no_rejected_sample`);
  * each sample names its artifact, the platform's verdict, the local verdict and
    its **source** (where the platform's verdict came from), and one artifact id
    appears once with one verdict (`calibration_sample_contradiction` otherwise);
  * the local check must reject **every** sample the platform rejected
    (`calibration_missed_rejection` — the OM1-11 shape) and accept every sample
    the platform accepted (`calibration_false_positive`);
  * the record names the **gate it calibrated** and that gate's digest; when the
    gate's bytes have changed since, the record no longer calibrates it
    (`gate_changed_since_calibration`). The digest folds CRLF to LF, so a
    checkout's line endings do not void a record;
  * an advisory (non-blocking) gate blocks nothing but must say why it is advisory
    (`advisory_reason_missing`); a record that merely claims calibration with no
    samples is `calibration_claim_without_evidence`;
  * no records at all is `records_none` — an empty calibration file proves
    nothing.

The shipped record is `docs/controls/calibration.json`, written by
`scripts/build_calibration.py` from `docs/controls/calibration-corpus/` and read
by `core/control_registry.py --check`, which refuses a blocking gate that is not
calibrated (CTL-6: only a calibrated gate blocks).

A verdict word that is neither `accepted` nor `rejected` is `calibration_bad_verdict`.

Stdlib only, Python 3.10.

CLI:
  python core/gate_calibration.py --record calibration.json
"""
import argparse
import hashlib
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import gate_base  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "ctl-6-uncalibrated-gate",
    "ctl-6-local-passes-platform-rejected",
    "ctl-6-no-agreed-sample",
    "ctl-6-claim-without-evidence",
    "ctl-6-no-rejected-sample",
    "ctl-6-gate-changed",
    "ctl-6-records-none",
)

VERDICTS = ("accepted", "rejected")
RECORD_FIELDS = ("gate", "blocking", "samples")
SAMPLE_FIELDS = ("artifact_id", "platform", "local", "source")


class GateRefused(RuntimeError):
    """A blocking gate the harness refuses to trust."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


def _gate_digest(path):
    """The gate's digest as the record binds it, folded to LF.

    The digest is over the gate's text with CRLF folded to LF: a record shipped
    in this repository must not stop calibrating its gate because a checkout
    turned the line endings around (Windows runners check out CRLF). Nothing
    else is normalised — one changed byte of content is a changed gate.
    """
    resolved = os.path.abspath(str(path))
    source = gate_base.Source("gate", resolved)
    raw = gate_base.read_required([source]).value("gate")
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def evaluate(record, base_dir=None):
    """One gate's calibration verdict, with the counts that justify it."""
    if not isinstance(record, dict):
        raise GateRefused("calibration_bad_verdict", "a record must be an object")
    missing = [name for name in RECORD_FIELDS if name not in record]
    if missing:
        raise GateRefused("calibration_bad_verdict", f"record is missing {missing}")
    gate = record["gate"]
    if not isinstance(gate, str) or not gate:
        raise GateRefused("calibration_bad_verdict", "a record names its gate")
    blocking = record["blocking"]
    samples = record["samples"]
    if not isinstance(blocking, bool):
        raise GateRefused("calibration_bad_verdict",
                          f"{gate}: blocking must be true or false")
    if not isinstance(samples, list):
        raise GateRefused("calibration_bad_verdict", f"{gate}: samples must be an array")
    counts = {"samples": len(samples), "agreed_accepted": 0,
              "agreed_rejected": 0, "missed": 0, "false_positive": 0}
    seen = {}
    for sample in samples:
        if not isinstance(sample, dict) or any(
                name not in sample for name in SAMPLE_FIELDS):
            raise GateRefused("calibration_sample_shape",
                              f"{gate}: a sample names artifact_id, platform, local "
                              f"and source")
        if not isinstance(sample["artifact_id"], str) or not sample["artifact_id"].strip():
            raise GateRefused("calibration_sample_shape",
                              f"{gate}: a sample names no artifact")
        if not isinstance(sample["source"], str) or not sample["source"].strip():
            raise GateRefused("calibration_sample_shape",
                              f"{gate}: {sample['artifact_id']!r} names no source")
        if sample["platform"] not in VERDICTS or sample["local"] not in VERDICTS:
            raise GateRefused("calibration_bad_verdict",
                              f"{gate}: {sample!r} carries a verdict outside "
                              f"{list(VERDICTS)}")
        previous = seen.get(sample["artifact_id"])
        if previous is not None and previous != (sample["platform"], sample["local"]):
            raise GateRefused("calibration_sample_contradiction",
                              f"{gate}: {sample['artifact_id']!r} carries two verdicts")
        seen[sample["artifact_id"]] = (sample["platform"], sample["local"])
        if sample["platform"] == "rejected" and sample["local"] == "accepted":
            counts["missed"] += 1
        elif sample["platform"] == "accepted" and sample["local"] == "rejected":
            counts["false_positive"] += 1
        elif sample["platform"] == "accepted":
            counts["agreed_accepted"] += 1
        else:
            counts["agreed_rejected"] += 1
    if not blocking:
        reason = record.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise GateRefused("advisory_reason_missing",
                              f"{gate}: an advisory gate says why it is advisory")
        return {"gate": gate, "blocking": False, "calibrated": False,
                "code": "gate_advisory", "detail": reason, "counts": counts}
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
    if counts["false_positive"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_false_positive",
                "detail": f"the local check rejected {counts['false_positive']} "
                          f"sample(s) the platform accepted", "counts": counts}
    if not counts["agreed_rejected"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_no_rejected_sample",
                "detail": "no sample the platform rejected, so the check was never "
                          "shown able to refuse", "counts": counts}
    if not counts["agreed_accepted"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_no_agreement",
                "detail": "no sample the platform accepted is also accepted locally",
                "counts": counts}
    gate_file = record.get("gate_file")
    gate_digest = record.get("gate_digest")
    if not isinstance(gate_file, str) or not isinstance(gate_digest, str):
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_gate_unbound",
                "detail": "the record names no gate_file and gate_digest",
                "counts": counts}
    base = os.path.abspath(base_dir or os.getcwd())
    resolved = gate_file if os.path.isabs(gate_file) else os.path.join(
        base, *gate_file.split("/"))
    try:
        actual = _gate_digest(resolved)
    except gate_base.InputRefused as exc:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "gate_changed_since_calibration",
                "detail": f"the gate cannot be read: {exc.code}", "counts": counts}
    if actual != gate_digest:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "gate_changed_since_calibration",
                "detail": f"{gate_file} is {actual}, the record names {gate_digest}",
                "counts": counts}
    return {"gate": gate, "blocking": True, "calibrated": True, "code": None,
            "detail": "", "counts": counts}


def require_blocking(record, base_dir=None):
    """True when a blocking gate may block; raises GateRefused otherwise."""
    verdict = evaluate(record, base_dir=base_dir)
    if verdict["blocking"] and not verdict["calibrated"]:
        raise GateRefused(verdict["code"], verdict["detail"])
    return verdict["calibrated"]


def load(path, base_dir=None):
    """Every record in one file, read through the gate base; empty is refused."""
    document = gate_base.read_json_file(path, kind="json-array", name="records")
    if not document:
        raise GateRefused("records_none", "the calibration file holds no record")
    base = base_dir or os.path.dirname(os.path.abspath(str(path)))
    records = []
    for record in document:
        evaluate(record, base_dir=base)
        records.append(dict(record))
    return records


def evaluate_all(records, base_dir=None):
    if not records:
        raise GateRefused("records_none", "no calibration record")
    verdicts = [evaluate(record, base_dir=base_dir) for record in records]
    blocking = [verdict for verdict in verdicts if verdict["blocking"]]
    bad = [verdict for verdict in blocking if not verdict["calibrated"]]
    if not blocking:
        return {"ok": False, "code": "gate_uncalibrated",
                "detail": "no blocking gate carries a calibration record",
                "blocking": 0, "advisory": len(verdicts), "calibrated": 0,
                "verdicts": verdicts}
    return {"ok": not bad, "code": bad[0]["code"] if bad else None,
            "blocking": len(blocking), "advisory": len(verdicts) - len(blocking),
            "calibrated": len([v for v in blocking if v["calibrated"]]),
            "verdicts": verdicts}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check gate calibration records.")
    parser.add_argument("--record", required=True)
    parser.add_argument("--base-dir", default=None,
                        help="where the record's gate_file paths resolve; "
                             "defaults to the record file's directory")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        base = args.base_dir or os.path.dirname(os.path.abspath(args.record))
        report = evaluate_all(load(args.record, base_dir=base), base_dir=base)
    except (GateRefused, gate_base.InputRefused) as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": getattr(exc, "detail", str(exc)),
                          "counts": getattr(exc, "counts", {})}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
