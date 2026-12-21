#!/usr/bin/env python3
"""outbound_scan — the scanner call interface, fail-closed (STO-6).

Every write the harness sends outside its own volume (a tracker comment, a code
host write, a page) must pass this check first. The scan engine lands in S1b;
until it does, the default scanner is unwired and refuses every outbound write.
That is the point: a component that has not been wired cannot be assumed to
have allowed anything.

The interface is deliberately small so S1b's engine can be injected without
touching callers:

    verdict = scan(op, target, body=..., policy=..., scanner=engine)
    require_allowed(...)                      # raises OutboundRefused

`scanner` is either an object with `.scan(op, target, body=, policy=)` or a
callable with the same arguments. Fail-closed rules:

  * no scanner -> the unwired stub refuses;
  * a scanner that raises -> refused, with the exception type named, never the
    body (the body may be the sensitive text);
  * an answer that is not an explicit `allowed is True` -> refused. A missing
    answer, a truthy string, or a reason without a verdict is not permission.

A verdict is never inferred from the fact that a policy file exists; the
project's `data_policy` decides what the engine is asked to enforce (STO-7).

Stdlib only, Python 3.10.
"""
from typing import NamedTuple

SCANNER_UNWIRED = "scanner_unwired"
SCANNER_ERROR = "scanner_error"

OPS = ("write", "append", "delete", "rename", "install")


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


class UnwiredScanner:
    """The S1a stub: refuses every outbound write until S1b wires an engine."""

    unwired = True
    name = "unwired"

    def scan(self, op, target, body=None, policy=None):
        return Verdict(False, f"{SCANNER_UNWIRED}: the scan engine lands in S1b; "
                              f"no outbound {op} is allowed before it does")


def default_scanner():
    return UnwiredScanner()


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
    engine = scanner if scanner is not None else default_scanner()
    try:
        if hasattr(engine, "scan"):
            value = engine.scan(op, target, body=body, policy=policy)
        else:
            value = engine(op, target, body=body, policy=policy)
    except Exception as exc:  # fail closed; do not echo the body
        return Verdict(False, f"{SCANNER_ERROR}: {type(exc).__name__}: {exc}")
    return _coerce(value)


def require_allowed(op, target, body=None, policy=None, scanner=None):
    """scan() plus the refusal. Returns the Verdict when allowed."""
    verdict = scan(op, target, body=body, policy=policy, scanner=scanner)
    if verdict.allowed is not True:
        raise OutboundRefused(op, target, verdict.reason)
    return verdict
