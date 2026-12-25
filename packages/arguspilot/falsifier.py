"""falsifier.py — COU-3: root-cause and absence claims carry a falsifier; an
outage claim carries a probe and a positive control.

Plan line 171 (COU-3) and 4.3 row S8. A claim that cannot name what would show
it false is an opinion, not evidence, and this module refuses to let it into a
council finding. Two shapes are held apart:

  * a **root-cause** or **absence** claim needs a `falsifier`: the observation
    that would disprove it. Empty, a placeholder, or the claim repeated is no
    falsifier;
  * an **outage** claim needs a `probe` AND a `positive_control`: the probe run
    against a case known to be positive, so "nothing answered" is shown to be a
    real negative (5 #37, 5.1 owner row).

A batch reports every bad item by index and keeps the good ones, so one bad
row neither hides the others nor stops the read. A foreign field is refused,
never ignored. The council record writer validates every open finding through
`validate_finding`, so the rule has a production caller.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/falsifier.py check --claims claims.json
  python packages/arguspilot/falsifier.py fuzz --seed 5 --count 60
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
for _path in (str(_REPO / "core"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gate_base  # noqa: E402

CONTROLS = (
    "cou-3-root-cause-falsifier",
    "cou-3-outage-positive-control",
)

CLAIM_KINDS = ("root_cause", "absence", "outage", "other")
NEEDS_FALSIFIER = ("root_cause", "absence")
PLACEHOLDERS = frozenset({"", "none", "n/a", "na", "tbd", "-", "same"})

CLAIM_FALSIFIER_MISSING = "claim_falsifier_missing"
CLAIM_PROBE_MISSING = "claim_probe_missing"
CLAIM_POSITIVE_CONTROL_MISSING = "claim_positive_control_missing"
CLAIM_KIND_REFUSED = "claim_kind_refused"
CLAIM_SHAPE_REFUSED = "claim_shape_refused"
CLAIM_BATCH_REFUSED = "claim_batch_refused"

_FIELDS = {
    "root_cause": {"kind", "text", "falsifier"},
    "absence": {"kind", "text", "falsifier"},
    "outage": {"kind", "text", "probe", "positive_control"},
    "other": {"kind", "text"},
}
_INPUT_CODES = {
    "input_empty": "claim_batch_refused",
    "input_missing": "claim_batch_refused",
    "input_unreadable": "claim_batch_refused",
    "input_shape": "claim_shape_refused",
}


class ClaimRefused(RuntimeError):
    """A claim this module refuses; `code` names the rule."""

    def __init__(self, code, detail="", **extra):
        self.code = code
        self.detail = detail
        self.extra = extra
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _refuse(code, detail, **extra):
    raise ClaimRefused(code, detail, **extra)


def _text(claim, name):
    value = claim.get(name)
    if not isinstance(value, str) or not value.strip():
        _refuse(CLAIM_SHAPE_REFUSED, "%s is a non-empty string" % name)
    return value.strip()


def _falsifier(claim):
    value = claim.get("falsifier")
    if not isinstance(value, str) or not value.strip():
        _refuse(CLAIM_FALSIFIER_MISSING,
                "a falsifier is a non-empty string")
    value = value.strip()
    folded = value.casefold()
    if folded in PLACEHOLDERS:
        _refuse(CLAIM_FALSIFIER_MISSING,
                "a placeholder is not a falsifier: %r" % value)
    if folded == claim["text"].strip().casefold():
        _refuse(CLAIM_FALSIFIER_MISSING,
                "the claim repeated is not a falsifier")
    return value


def validate(claim):
    """One claim, or a typed refusal. Never a traceback for a wrong shape."""
    if not isinstance(claim, dict):
        _refuse(CLAIM_SHAPE_REFUSED,
                "a claim is an object, found %s" % type(claim).__name__)
    kind = claim.get("kind")
    if kind not in CLAIM_KINDS:
        _refuse(CLAIM_KIND_REFUSED, "%r is not one of %s"
                % (kind, list(CLAIM_KINDS)))
    unknown = sorted(set(claim) - _FIELDS[kind])
    if unknown:
        _refuse(CLAIM_SHAPE_REFUSED,
                "%s carries a field this rule does not know: %s"
                % (kind, unknown), fields=unknown)
    text = _text(claim, "text")
    out = {"ok": True, "kind": kind, "text": text}
    if kind in NEEDS_FALSIFIER:
        out["falsifier"] = _falsifier(claim)
    elif kind == "outage":
        probe = claim.get("probe")
        control = claim.get("positive_control")
        if not isinstance(probe, str) or not probe.strip():
            _refuse(CLAIM_PROBE_MISSING, "a probe is a non-empty string")
        if not isinstance(control, str) or not control.strip():
            _refuse(CLAIM_POSITIVE_CONTROL_MISSING,
                    "a positive control is a non-empty string")
        probe = probe.strip()
        control = control.strip()
        if probe.casefold() in PLACEHOLDERS:
            _refuse(CLAIM_PROBE_MISSING, "a placeholder is not a probe")
        if control.casefold() in PLACEHOLDERS:
            _refuse(CLAIM_POSITIVE_CONTROL_MISSING,
                    "a placeholder is not a positive control")
        if probe.casefold() == control.casefold():
            _refuse(CLAIM_POSITIVE_CONTROL_MISSING,
                    "the positive control is the probe itself")
        out["probe"] = probe
        out["positive_control"] = control
    return out


def check_claims(claims):
    """Every item judged, every bad item named by index; one bad item does not
    stop the others."""
    if not isinstance(claims, list):
        _refuse(CLAIM_BATCH_REFUSED,
                "claims is a list, found %s" % type(claims).__name__)
    results = []
    failed = []
    for index, claim in enumerate(claims):
        try:
            answer = validate(claim)
        except ClaimRefused as exc:
            results.append({"index": index, "ok": False, "code": exc.code,
                            "detail": exc.detail})
            failed.append(index)
        else:
            results.append({"index": index, "ok": True, "claim": answer})
    out = {"schema": "bvh.falsifier.batch/1", "ok": not failed,
           "results": results, "failed": failed, "count": len(claims)}
    if failed:
        out["code"] = results[failed[0]]["code"]
    return out


def validate_finding(finding):
    """The council record writer's gate: an open finding carries a valid claim."""
    if not isinstance(finding, dict):
        _refuse(CLAIM_SHAPE_REFUSED,
                "a finding is an object, found %s" % type(finding).__name__)
    claim = finding.get("claim")
    if claim is None:
        _refuse(CLAIM_SHAPE_REFUSED, "a finding carries its claim")
    answer = validate(claim)
    return {"id": finding.get("id"), "class": finding.get("class"),
            "claim": answer}


def _read(path):
    source = gate_base.Source("claims", str(path), kind="json-array")
    row = gate_base.read_one(source)
    if not row.ok:
        raise ClaimRefused(_INPUT_CODES.get(row.code, CLAIM_SHAPE_REFUSED),
                           row.detail or row.code, input_code=row.code)
    return row.payload


def _fuzz(seed, count):
    rng = random.Random(seed)
    steps = 0
    texts = ["the scheduler skipped the lane", "no test covers this branch",
             "the host was down", "a plain note", ""]
    for _ in range(count):
        kind = rng.choice(CLAIM_KINDS + ("guess",))
        claim = {"kind": kind,
                 "text": rng.choice(texts) or "a plain note"}
        if rng.random() < 0.7:
            claim["falsifier"] = rng.choice(
                ["replay the tick with a free slot", "none", "", claim["text"],
                 "call the endpoint from a second host"])
        if rng.random() < 0.7:
            claim["probe"] = rng.choice(["call the health endpoint", "", "none"])
        if rng.random() < 0.7:
            claim["positive_control"] = rng.choice(
                ["a known-live fake answers", "", "none",
                 claim.get("probe") or "call the health endpoint"])
        if rng.random() < 0.15:
            claim["surprise"] = True
        steps += 1
        try:
            answer = validate(claim)
        except ClaimRefused as exc:
            assert exc.code in {
                CLAIM_FALSIFIER_MISSING, CLAIM_PROBE_MISSING,
                CLAIM_POSITIVE_CONTROL_MISSING, CLAIM_KIND_REFUSED,
                CLAIM_SHAPE_REFUSED}, exc.code
            continue
        assert answer["kind"] in CLAIM_KINDS
        if answer["kind"] in NEEDS_FALSIFIER:
            assert answer.get("falsifier")
        if answer["kind"] == "outage":
            assert answer.get("probe") and answer.get("positive_control")
            assert answer["probe"].casefold() != \
                answer["positive_control"].casefold()
        assert validate(claim) == answer, "a claim is not repeatable"
        # a batch keeps the good ones and names the bad one by index
        steps += 1
        batch = check_claims([claim, {"kind": "root_cause", "text": "no falsifier"}])
        assert batch["failed"] == [1], batch
        assert batch["results"][0]["ok"] is True
    # a kill: the file is gone; a repeat: the same gone file answers the same
    steps += 2
    for _ in range(2):
        try:
            _read("no-such-dir/no-such-claims.json")
        except ClaimRefused as exc:
            assert exc.code == CLAIM_BATCH_REFUSED, exc.code
        else:
            raise AssertionError("a missing batch was read as empty")
    return {"ok": True, "seed": seed, "count": count, "steps": steps}


def _print(payload):
    print(json.dumps(payload, indent=2, sort_keys=True))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="falsifier.py")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--claims", required=True)
    fuzz = sub.add_parser("fuzz")
    fuzz.add_argument("--seed", type=int, required=True)
    fuzz.add_argument("--count", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            answer = check_claims(_read(args.claims))
            _print(answer)
            return 0 if answer["ok"] else 2
        _print(_fuzz(args.seed, args.count))
        return 0
    except ClaimRefused as exc:
        _print({"refused": exc.code, "code": exc.code, "detail": exc.detail})
        return 2
    except (ValueError, TypeError, KeyError, OSError) as exc:
        _print({"refused": CLAIM_SHAPE_REFUSED, "code": CLAIM_SHAPE_REFUSED,
                "detail": "%s: %s" % (type(exc).__name__, exc)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
