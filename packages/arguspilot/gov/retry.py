#!/usr/bin/env python3
"""gov.retry — one classified retry, in the same session (GOV-3, R096).

A failure is retried **only** when it is classified as one of the two classes
that may be retried, and then **once**:

| class | the evidence it comes from | retried |
|---|---|---|
| `rate_limited` | 429, or the provider's own limit words | once, in the same session |
| `transient` | 5xx, a timeout, a dropped connection | once, in the same session |
| `permanent` | 400/401/403/404/409/422, a refused or invalid request | never; held |
| `unclassified` | anything else | never; R096's "not classified is not retried" |

RQ5-28 stops after one retry: the second decision on the same turn answers
`retry: False` with `reason: "one retry only"`. A rate-limit resume stays in the
session it started in — a new session would lose the lane's context and would be
a second lane on the same work.

The classifier reads a small structured failure record (`status`, `reason`,
`text`), never a free-form model answer. Python 3.10, stdlib only.
"""
import re
import sys
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import interfaces as ifc  # noqa: E402

INTERFACE = "gov.retry"
CLASSES = ("rate_limited", "transient", "permanent", "unclassified")
RETRYABLE = ("rate_limited", "transient")
#: RQ5-28: one retry, then the turn stops and the lane is told.
MAX_RETRIES = 1
PERMANENT_STATUSES = (400, 401, 403, 404, 409, 422)
TRANSIENT_STATUSES = (500, 502, 503, 504)
RATE_WORDS = re.compile(
    r"(?i)\b(rate[\s_-]?limit\w*|429|quota|out of credit|limit has reset)\b")
PERMANENT_WORDS = ("refused", "invalid", "unauthorised", "unauthorized",
                   "not_found", "permanent")
TRANSIENT_WORDS = ("timeout", "timed out", "disconnected", "connection_reset",
                   "temporarily unavailable")


class RetryRefused(RuntimeError):
    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


def classify(failure):
    """One class from the closed list. **The status decides first**; the words
    only where the failure carries no status, because a message can hold any
    word (a 401 whose text says "429" is an authentication failure)."""
    if not isinstance(failure, dict):
        raise RetryRefused("classify", ifc.REQUEST_INVALID,
                           "a failure record is an object")
    status = failure.get("status")
    if isinstance(status, bool) or not isinstance(status, int):
        status = None
    if status is not None:
        if status == 429:
            return "rate_limited"
        if 500 <= status <= 599:
            return "transient"
        if 200 <= status <= 399:
            return "permanent"          # not a failure at all: never retried
        if 400 <= status <= 499:
            return "permanent"
        return "unclassified"
    reason = str(failure.get("reason") or "").strip().lower()
    text = str(failure.get("text") or "")
    if any(word in reason for word in PERMANENT_WORDS):
        return "permanent"
    if reason in TRANSIENT_WORDS:
        return "transient"
    if RATE_WORDS.search(reason) or RATE_WORDS.search(text):
        return "rate_limited"
    return "unclassified"


def decide(failure, attempts=0):
    """Whether this failure is retried, and why not when it is not."""
    cls = classify(failure)
    if cls not in RETRYABLE:
        held = cls == "permanent"
        return {"class": cls, "retry": False, "hold": held, "attempt": attempts,
                "reason": ("a permanent refusal is held, not retried" if held
                           else "the failure is not classified, so it is not "
                                "retried")}
    if attempts >= MAX_RETRIES:
        return {"class": cls, "retry": False, "hold": False,
                "attempt": attempts, "reason": "one retry only"}
    return {"class": cls, "retry": True, "hold": False, "attempt": attempts + 1,
            "reason": "the failure is classified and this is its first retry",
            "same_session": True}


def resumed_session(session_id, decision):
    """The session the retry runs in: the one it started in, never a new one."""
    if not decision.get("retry"):
        raise RetryRefused("resume", ifc.ILLEGAL_TRANSITION,
                           "a failure that is not retried has no resume")
    if not isinstance(session_id, str) or not session_id.strip():
        raise RetryRefused("resume", ifc.ARGUMENT_MISSING, "no session")
    return session_id
