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
#: The first wait; each further attempt doubles it (the plan's "growing wait",
#: inside the one-retry limit). A caller may lower it for a short smoke run.
WAIT_BASE_S = 30.0
PERMANENT_STATUSES = (400, 401, 403, 404, 409, 422)
TRANSIENT_STATUSES = (500, 502, 503, 504)
#: A turn's own words that mean the provider failed it (GOV-2's "passing
#: provider error"). `stop` and `completed` are not failures.
FAILED_REASONS = ("rate_limit", "rate_limited", "429", "error", "failed",
                  "timeout", "timed_out", "transient", "unavailable")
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


def wait_for(attempt, base=None):
    """The wait before attempt `attempt` (1 for the first): the base, doubling.

    One number the ledger can hold as a due time, so a restarted governor waits
    the same length as the one that classified the failure.
    """
    number = int(attempt or 0)
    if number < 1:
        return 0.0
    step = float(WAIT_BASE_S if base is None else base)
    if step <= 0:
        return 0.0
    return step * (2 ** (number - 1))


def plan(failure, attempts=0, base=None):
    """`decide` plus the wait and the due time it implies (the tick's one answer)."""
    answer = decide(failure, attempts)
    answer["wait_s"] = (wait_for(answer.get("attempt") or attempts + 1, base)
                        if answer.get("retry") else 0.0)
    answer["failure"] = dict(failure or {})
    return answer


def failure_of(turn):
    """The provider failure one ended turn carries, or None.

    A turn that ended `stop`/`completed` carries none. The host's own turn view
    carries the error as a record (`status_code`, `code`, `provider_error_code`,
    `message`), so `classify` receives its own shape and never reads prose; a
    turn whose `end_reason` is `error` without a record is still a failure, and
    a step's own error is read the same way.
    """
    if not isinstance(turn, dict):
        return None
    error = turn.get("error")
    mapped = _failure(error)
    if mapped is not None:
        return mapped
    steps = turn.get("steps")
    if isinstance(steps, list) and steps:
        last = steps[-1] if isinstance(steps[-1], dict) else {}
        mapped = _failure(last.get("error"))
        if mapped is not None:
            return mapped
        if str(last.get("outcome") or "").strip().lower() in ("error", "failed"):
            return {"reason": str(last.get("finish_reason") or "error")}
    if str(turn.get("end_reason") or "").strip().lower() == "error":
        return {"reason": "error"}
    reason = str(turn.get("finish_reason") or "").strip().lower()
    if reason and reason not in ("stop", "completed", "complete", "success"):
        if any(word == reason or word in reason for word in FAILED_REASONS):
            return {"reason": reason}
    return None


def _failure(error):
    """The host's error record in `classify`'s shape, or None when it is none."""
    if not isinstance(error, dict) or not error:
        return None
    status = error.get("status_code", error.get("status"))
    if isinstance(status, bool) or not isinstance(status, int):
        status = None
    reason = error.get("code") or error.get("provider_error_code") \
        or error.get("reason")
    text = error.get("message") or error.get("text")
    if status is None and not reason and not text:
        return None
    return {"status": status, "reason": reason, "text": text}


def resumed_session(session_id, decision):
    """The session the retry runs in: the one it started in, never a new one."""
    if not decision.get("retry"):
        raise RetryRefused("resume", ifc.ILLEGAL_TRANSITION,
                           "a failure that is not retried has no resume")
    if not isinstance(session_id, str) or not session_id.strip():
        raise RetryRefused("resume", ifc.ARGUMENT_MISSING, "no session")
    return session_id
