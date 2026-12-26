#!/usr/bin/env python3
"""outbound_scan — the scanner call interface (STO-6), fail-closed.

Every write the harness sends outside its own volume (a tracker comment, a code
host write, a page) must pass this check first. The engine is
`core/scan_engine.py`; S1a shipped the interface with an unwired stub that
refused every write, and S1b wired the engine behind it without changing a
caller.

    verdict = scan(op, target, body=..., policy=..., scanner=engine)
    require_allowed(...)                      # raises OutboundRefused

`scanner` is either an object with `.scan(op, target, body=, policy=)` or a
callable with the same arguments. Without a scanner the *policy* decides: a
policy naming a wired engine gets that engine, and no policy at all keeps the
S1a stub that refuses everything. Fail-closed rules:

  * no policy and no scanner -> the unwired stub refuses;
  * a policy naming a scan that is not wired -> refused, named;
  * a scanner that raises -> refused, with the exception type named, never the
    body (the body may be the sensitive text);
  * an answer that is not an explicit `allowed is True` -> refused. A missing
    answer, a truthy string, or a reason without a verdict is not permission.

A verdict is never inferred from the fact that a policy file exists; the
project's `data_policy` decides what the engine is asked to enforce (STO-7).

Stdlib only, Python 3.10.
"""
import importlib.util
import os
from pathlib import Path
from typing import NamedTuple

SCANNER_UNWIRED = "scanner_unwired"
SCANNER_ERROR = "scanner_error"

OPS = ("write", "append", "delete", "rename", "install")

_ENGINE_MODULE = None


class Verdict(NamedTuple):
    allowed: bool
    reason: str


class OutboundRefused(RuntimeError):
    """An outbound write the scanner did not explicitly allow."""

    def __init__(self, op, target, reason):
        self.op = op
        self.target = target
        self.reason = reason
        super().__init__(f"outbound {op} to {target} refused: {reason}")


class ConfigRefused(ValueError):
    """A `data_policy` that cannot be wired (STO-7: dispatch refuses on it)."""


class UnwiredScanner:
    """The S1a stub: refuses every outbound write that has no policy."""

    unwired = True
    name = "unwired"

    def scan(self, op, target, body=None, policy=None):
        return Verdict(False, f"{SCANNER_UNWIRED}: no policy names a wired scan "
                              f"engine, so no outbound {op} is allowed")


def default_scanner():
    return UnwiredScanner()


def _engine_module():
    """core/scan_engine.py, beside this file (repo or flat install)."""
    global _ENGINE_MODULE
    if _ENGINE_MODULE is None:
        path = Path(os.path.dirname(os.path.abspath(__file__))) / "scan_engine.py"
        spec = importlib.util.spec_from_file_location("_outbound_scan_engine", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _ENGINE_MODULE = mod
    return _ENGINE_MODULE


def scanner_for(policy):
    """The engine a policy names. Raises ConfigRefused for an unwired scan."""
    engine_module = _engine_module()
    try:
        return engine_module.Engine(policy)
    except engine_module.PolicyRefused as exc:
        message = str(exc)
        if message.startswith(SCANNER_UNWIRED):
            raise ConfigRefused(message[len(SCANNER_UNWIRED) + 2:]) from None
        raise ConfigRefused(message) from None


def _coerce(value):
    """Turn a scanner's answer into a Verdict; anything but an explicit True refuses."""
    if isinstance(value, Verdict):
        if value.allowed is True:
            return value
        return Verdict(False, value.reason or SCANNER_UNWIRED)
    if value is None:
        return Verdict(False, f"{SCANNER_UNWIRED}: the scanner returned no verdict")
    allowed = getattr(value, "allowed", None)
    reason = getattr(value, "reason", "") or ""
    if allowed is True:
        return Verdict(True, reason)
    return Verdict(False, reason or SCANNER_UNWIRED)


def scan(op, target, body=None, policy=None, scanner=None):
    """Ask the scanner. Returns a Verdict; never raises for a refused write."""
    if op not in OPS:
        return Verdict(False, f"{SCANNER_ERROR}: unknown operation {op!r}")
    engine = scanner
    if engine is None:
        if policy is not None:
            try:
                engine = scanner_for(policy)
            except ConfigRefused as exc:
                text = str(exc)
                if text.startswith("unwired_scan"):
                    return Verdict(False, f"{SCANNER_UNWIRED}: {text}")
                return Verdict(False, f"policy_refused: {text}")
        else:
            engine = default_scanner()
    try:
        if hasattr(engine, "scan"):
            value = engine.scan(op, target, body=body, policy=policy)
        else:
            value = engine(op, target, body=body, policy=policy)
    except Exception as exc:  # fail closed; do not echo the body
        return Verdict(False, f"{SCANNER_ERROR}: {type(exc).__name__}: {exc}")
    return _coerce(value)


#: The gate this module is, as `docs/controls/calibration.json` names it.
GATE = "outbound-scan"


def calibration_path():
    """The calibration records, beside the repository's controls (CTL-6)."""
    here = Path(__file__).resolve().parent
    return here.parent / "docs" / "controls" / "calibration.json"


def blocking(records=None):
    """May this gate block? (CTL-6: only a calibrated gate blocks.)

    The record is the one `docs/controls/calibration.json` names for
    `outbound-scan`; a gate whose record is missing, uncalibrated, advisory, or
    bound to another digest of `scan_engine.py` does **not** block. The answer
    is the record's own verdict, or the reason it is not one.
    """
    import gate_calibration
    path = Path(records) if records is not None else calibration_path()
    try:
        loaded = gate_calibration.load(str(path))
    except Exception as exc:                     # noqa: BLE001 - by its own words
        return False, "%s: %s" % (getattr(exc, "code", None)
                                  or type(exc).__name__, exc)
    mine = [one for one in loaded if one.get("gate") == GATE]
    if not mine:
        return False, ("gate_uncalibrated: %s names no %s record"
                       % (path, GATE))
    try:
        # `gate_file` is repo-relative (S11f-B's builder writes it that way), so
        # the base is the repository root the records sit under: <root>/docs/controls
        verdict = gate_calibration.evaluate(
            mine[-1], base_dir=str(Path(path).resolve().parent.parent.parent))
    except Exception as exc:                     # noqa: BLE001 - by its own words
        return False, "%s: %s" % (getattr(exc, "code", None)
                                  or type(exc).__name__, exc)
    if verdict["blocking"] and verdict["calibrated"]:
        return True, ""
    return False, "%s: %s" % (verdict["code"], verdict["detail"])


def require_allowed(op, target, body=None, policy=None, scanner=None,
                    records=None):
    """scan() plus the refusal — from a calibrated gate, or not at all (CTL-6).

    Only a gate whose calibration says it may block raises `OutboundRefused`.
    An uncalibrated one lets the write through and says so in the verdict's own
    reason (`gate_uncalibrated`, `gate_advisory`, `gate_changed_since_
    calibration`, or the record's reader refusing); the plan's rule is "only
    owner-ruled, calibrated gates block", so the refusal is the calibrated
    gate's act, never its absence.
    """
    verdict = scan(op, target, body=body, policy=policy, scanner=scanner)
    if verdict.allowed is not True:
        may_block, why = blocking(records)
        if not may_block:
            return Verdict(True, "%s: the %s gate may not block (%s); the write "
                                 "is allowed and this is recorded"
                           % (verdict.reason, GATE, why))
        raise OutboundRefused(op, target, verdict.reason)
    return verdict
