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
#: The calibration corpus (r49, CTL-6#1/#2): the record names it and its digest,
#: and the checker runs the gate over it. One corpus, like the count corpus — a
#: record over a corpus of its own proves nothing. L-2: the path is fixed here,
#: under the base the gate resolves in; a record cannot move the checker to
#: another file.
CORPUS_SCHEMA = "bvh.calibration.cases/1"
CORPUS_CASE_FIELDS = ("id", "gate", "file", "platform", "local_expected", "source")
CORPUS_PATH = "docs/controls/calibration-corpus/cases.json"
REPO_ROOT = os.path.dirname(_HERE)


def measured_verdict(gate, body, spec):
    """The shipped check's answer on one corpus case, as a verdict word.

    One implementation, used by the builder (`scripts/build_calibration.py`) and
    by the checker: the record's `local` column is never believed, it is compared
    with this answer. A gate with no shipped check is refused, not calibrated.
    """
    if gate == "outbound-scan":
        import scan_engine
        policy = spec.get("policy") or {}
        try:
            engine = scan_engine.Engine(policy)
            answer = engine.scan("write", "calibration-case", body=body,
                                 policy=policy)
        except scan_engine.PolicyRefused as exc:
            # L-6: a policy the gate refuses is a named refusal, never a raw
            # traceback from a checker reading a corpus it cannot measure.
            raise GateRefused("calibration_gate_unmeasurable",
                              f"the gate refuses its policy: {exc}") from None
        return "accepted" if getattr(answer, "allowed", None) is True else "rejected"
    raise GateRefused("calibration_gate_unmeasurable",
                      f"no shipped check is wired for the gate {gate!r}")


def read_corpus(path):
    """`(gates, cases)` of one calibration corpus, its bodies beside it."""
    source = gate_base.Source("corpus", os.path.abspath(str(path)),
                              kind="json-object")
    document = gate_base.read_required([source]).value("corpus")
    if not isinstance(document, dict) or document.get("schema") != CORPUS_SCHEMA:
        raise GateRefused("calibration_corpus_unreadable",
                          f"{path}: not a {CORPUS_SCHEMA} document")
    gates, cases = document.get("gates"), document.get("cases")
    if not isinstance(gates, dict) or not isinstance(cases, list):
        raise GateRefused("calibration_corpus_unreadable",
                          f"{path}: gates and cases are the corpus")
    for name, gate in gates.items():
        if not isinstance(gate, dict) or not isinstance(gate.get("file"), str) \
                or not gate["file"]:
            raise GateRefused("calibration_corpus_unreadable",
                              f"{path}: gate {name!r} names no file")
    folder = os.path.dirname(os.path.abspath(str(path)))
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or any(
                not isinstance(case.get(name), str) or not case.get(name).strip()
                for name in CORPUS_CASE_FIELDS):
            raise GateRefused("calibration_corpus_unreadable",
                              f"{path}: a case names none of {CORPUS_CASE_FIELDS}")
        if case["platform"] not in VERDICTS or \
                case["local_expected"] not in VERDICTS:
            raise GateRefused("calibration_corpus_unreadable",
                              f"{path}: {case['id']!r} carries a verdict outside "
                              f"{list(VERDICTS)}")
        if case["id"] in seen:
            raise GateRefused("calibration_corpus_unreadable",
                              f"{path}: two cases share the id {case['id']!r}")
        seen.add(case["id"])
        case_path(folder, case["file"])
    return gates, cases


class GateRefused(RuntimeError):
    """A blocking gate the harness refuses to trust."""

    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail or ""
        super().__init__(f"{code}: {self.detail}" if self.detail else code)


def _same_file(left, right):
    return os.path.normcase(os.path.realpath(str(left))) == os.path.normcase(
        os.path.realpath(str(right)))


def case_path(folder, relative):
    """One case body under the corpus folder; a path that leaves it is refused.

    L-2: `../outside.txt` and an absolute path are not case files of this
    corpus. The check is on the resolved path, so a `..` that happens to stay
    inside is still a path the corpus did not spell.
    """
    text = str(relative).replace("\\", "/")
    parts = text.split("/")
    if os.path.isabs(text) or os.path.splitdrive(text)[0] or any(
            part in ("", ".", "..") for part in parts):
        raise GateRefused("calibration_corpus_unreadable",
                          f"{relative}: the case file leaves the corpus folder")
    folder = os.path.abspath(str(folder))
    resolved = os.path.abspath(os.path.join(folder, *parts))
    if os.path.commonpath([resolved, folder]) != folder:
        raise GateRefused("calibration_corpus_unreadable",
                          f"{relative}: the case file leaves the corpus folder")
    return resolved


def corpus_digest(raw, cases, folder):
    """The corpus's digest: its text and every case file's bytes (L-2).

    `corpus_sha256` used to hash `cases.json` alone, so every body could be
    rewritten under the same digest. This one folds CRLF to LF like the gate's
    digest and covers each case's id, path and body in corpus order.
    """
    value = hashlib.sha256(raw.replace(b"\r\n", b"\n"))
    for case in cases:
        target = case_path(folder, case["file"])
        try:
            with open(target, "rb") as handle:
                body = handle.read()
        except OSError as exc:
            raise GateRefused("calibration_corpus_unreadable",
                              f"{case['file']} cannot be read: "
                              f"{type(exc).__name__}") from None
        value.update(b"\0id\0" + case["id"].encode("utf-8"))
        value.update(b"\0file\0" + case["file"].encode("utf-8"))
        value.update(b"\0body\0" + hashlib.sha256(
            body.replace(b"\r\n", b"\n")).digest())
    return value.hexdigest()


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


def measured_module_digest(gate):
    """The digest of the module `measured_verdict` actually runs for `gate`.

    L-2: the record names `gate_file` and binds its digest, but the checker
    executes a shipped module. The two must be the same code: a record that
    names `README.md` while `scan_engine` is measured is refused.
    """
    if gate == "outbound-scan":
        import scan_engine
        return _gate_digest(scan_engine.__file__)
    raise GateRefused("calibration_gate_unmeasurable",
                      f"no shipped check is wired for the gate {gate!r}")


def evaluate(record, base_dir=None, corpus_path=None):
    """One gate's calibration verdict, with the counts that justify it.

    `base_dir` is where `gate_file` and the fixed `CORPUS_PATH` resolve
    (L-2). `corpus_path` is the test seam: the corpus a caller has already
    fixed; the shipped CLI passes none and reads `CORPUS_PATH` under the base.
    """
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
        if previous is not None:
            if previous != (sample["platform"], sample["local"]):
                raise GateRefused("calibration_sample_contradiction",
                                  f"{gate}: {sample['artifact_id']!r} carries "
                                  f"two verdicts")
            # L-2: one artifact appears once, even with the same verdicts. A
            # duplicate folded into a dict hid a forged source.
            raise GateRefused("calibration_sample_contradiction",
                              f"{gate}: {sample['artifact_id']!r} appears twice")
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
    # r49 (CTL-6#1/#2): the local column is measured, not believed. The gate is
    # run over the corpus the record names and its digest is checked, and the
    # platform's verdict must be the corpus's, with the corpus's stated source.
    unbound = {"gate": gate, "blocking": True, "calibrated": False,
               "counts": counts}
    corpus_field = record.get("corpus")
    record_digest = record.get("corpus_sha256")
    if not isinstance(corpus_field, str) or not corpus_field.strip() or \
            not isinstance(record_digest, str) or not record_digest.strip():
        return dict(unbound, code="calibration_corpus_unbound",
                    detail="the record names no corpus and no corpus digest: the "
                           "local verdict would not be measured")
    # L-2: the corpus is the shipped one, at the path fixed above; the record's
    # `corpus` must name that file (under the base the gate resolved in). Its
    # digest covers every case body, and a case path may not leave the folder.
    expected = (os.path.abspath(corpus_path) if corpus_path is not None
                else os.path.join(base, *CORPUS_PATH.split("/")))
    named = corpus_field if os.path.isabs(corpus_field) else os.path.join(
        base, *corpus_field.split("/"))
    if not _same_file(named, expected):
        return dict(unbound, code="calibration_corpus_unbound",
                    detail=f"the record names {corpus_field!r}; the corpus is "
                           f"{CORPUS_PATH!r} under the base")
    try:
        raw = gate_base.read_required([gate_base.Source(
            "corpus", os.path.abspath(expected), kind="bytes")]).value("corpus")
        gates, cases = read_corpus(expected)
    except gate_base.InputRefused as exc:
        return dict(unbound, code="calibration_corpus_unreadable",
                    detail=f"the corpus cannot be read: {exc.code}")
    except GateRefused as exc:
        return dict(unbound, code=exc.code, detail=exc.detail)
    digest = corpus_digest(raw, cases, os.path.dirname(os.path.abspath(expected)))
    if digest != record_digest:
        return dict(unbound, code="calibration_corpus_changed",
                    detail=f"{corpus_field} is {digest}, the record names "
                           f"{record_digest}")
    spec = gates.get(gate)
    if not isinstance(spec, dict) or spec.get("file") != gate_file:
        return dict(unbound, code="calibration_gate_unbound",
                    detail=f"the corpus states no gate {gate!r} over {gate_file}")
    if actual != measured_module_digest(gate):
        return dict(unbound, code="calibration_gate_unmeasured",
                    detail=f"{gate_file} is not the module the check measures "
                           f"for {gate!r}")
    held = {one["artifact_id"]: one for one in samples}
    folder = os.path.dirname(os.path.abspath(expected))
    # L-1: the calibration's counts are the **measured** verdict against the
    # platform's, not the record's `local` column. A known miss (the platform
    # rejected what the gate passes) counts as missed even when the corpus's
    # `local_expected` and the record both claim the gate rejects it.
    measured_counts = {"samples": len(samples), "agreed_accepted": 0,
                       "agreed_rejected": 0, "missed": 0, "false_positive": 0}
    for case in [one for one in cases if one["gate"] == gate]:
        one = held.pop(case["id"], None)
        if one is None:
            return dict(unbound, code="calibration_unmeasured_sample",
                        detail=f"the corpus states the case {case['id']!r} the "
                               f"record does not")
        if one["platform"] != case["platform"]:
            return dict(unbound, code="calibration_platform_verdict",
                        detail=f"{case['id']}: the platform's verdict is the "
                               f"corpus's {case['platform']!r}, not "
                               f"{one['platform']!r}")
        if one["source"] != case["source"]:
            return dict(unbound, code="calibration_platform_source",
                        detail=f"{case['id']}: the source is not the corpus's "
                               f"stated one")
        try:
            with open(os.path.join(folder, *case["file"].split("/")), "r",
                      encoding="utf-8", newline="") as handle:
                body = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            return dict(unbound, code="calibration_corpus_unreadable",
                        detail=f"{case['file']} cannot be read: "
                               f"{type(exc).__name__}")
        try:
            measured = measured_verdict(gate, body, spec)
        except GateRefused as exc:
            return dict(unbound, code=exc.code, detail=exc.detail)
        if measured != case["local_expected"]:
            return dict(unbound, code="calibration_input_drift",
                        detail=f"{case['id']}: the corpus fixes "
                               f"{case['local_expected']!r}; the gate answers "
                               f"{measured!r}")
        if measured == case["platform"]:
            key = ("agreed_accepted" if measured == "accepted"
                   else "agreed_rejected")
            measured_counts[key] += 1
        elif measured == "accepted":
            measured_counts["missed"] += 1
        else:
            measured_counts["false_positive"] += 1
    if held:
        return dict(unbound, code="calibration_unmeasured_sample",
                    detail="the record holds sample(s) the corpus does not state: "
                           + ", ".join(sorted(held)))
    if measured_counts["missed"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_missed_rejection",
                "detail": f"the gate accepted {measured_counts['missed']} "
                          f"sample(s) the platform rejected",
                "counts": measured_counts}
    if measured_counts["false_positive"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_false_positive",
                "detail": f"the gate rejected {measured_counts['false_positive']} "
                          f"sample(s) the platform accepted",
                "counts": measured_counts}
    if not measured_counts["agreed_rejected"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_no_rejected_sample",
                "detail": "no sample the platform rejected, so the check was never "
                          "shown able to refuse", "counts": measured_counts}
    if not measured_counts["agreed_accepted"]:
        return {"gate": gate, "blocking": True, "calibrated": False,
                "code": "calibration_no_agreement",
                "detail": "no sample the platform accepted is also accepted "
                          "locally", "counts": measured_counts}
    return {"gate": gate, "blocking": True, "calibrated": True, "code": None,
            "detail": "", "counts": measured_counts}


def require_blocking(record, base_dir=None, corpus_path=None):
    """True when a blocking gate may block; raises GateRefused otherwise."""
    verdict = evaluate(record, base_dir=base_dir, corpus_path=corpus_path)
    if verdict["blocking"] and not verdict["calibrated"]:
        raise GateRefused(verdict["code"], verdict["detail"])
    return verdict["calibrated"]


def load(path, base_dir=None, corpus_path=None):
    """Every record in one file, read through the gate base; empty is refused."""
    document = gate_base.read_json_file(path, kind="json-array", name="records")
    if not document:
        raise GateRefused("records_none", "the calibration file holds no record")
    base = base_dir or os.path.dirname(os.path.abspath(str(path)))
    records = []
    for record in document:
        evaluate(record, base_dir=base, corpus_path=corpus_path)
        records.append(dict(record))
    return records


def evaluate_all(records, base_dir=None, corpus_path=None):
    if not records:
        raise GateRefused("records_none", "no calibration record")
    verdicts = [evaluate(record, base_dir=base_dir, corpus_path=corpus_path)
                for record in records]
    blocking = [verdict for verdict in verdicts if verdict["blocking"]]
    bad = [verdict for verdict in blocking if not verdict["calibrated"]]
    if not blocking:
        return {"ok": False, "code": "gate_uncalibrated",
                "detail": "no blocking gate carries a calibration record",
                "blocking": 0, "advisory": len(verdicts), "calibrated": 0,
                "verdicts": verdicts}
    return {"ok": not bad, "code": bad[0]["code"] if bad else None,
            "detail": bad[0]["detail"] if bad else "",
            "blocking": len(blocking), "advisory": len(verdicts) - len(blocking),
            "calibrated": len([v for v in blocking if v["calibrated"]]),
            "verdicts": verdicts}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check gate calibration records.")
    parser.add_argument("--record", required=True)
    parser.add_argument("--base-dir", default=None,
                        help="where the record's gate_file and the shipped "
                             "corpus resolve; defaults to this repository's root")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        base = args.base_dir or REPO_ROOT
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
