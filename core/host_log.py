#!/usr/bin/env python3
"""host_log — the one reader of the Kimi host's wire log (LED-6, facts F1..F7).

The facts are measured over this host's own logs (types and field names only) and
are the contract; the table below is the data the two readers share:

| id | fact |
|---|---|
| F1 | a person's prompt is written twice with one id and the same text: `turn.prompt` (origin `user`, trigger `normal`) and `context.append_message` (origin `user`) |
| F2 | a host notice (id `task:...`) is `prompt.steered` + `turn.prompt` (origin `task`, trigger `notify`) + `append_message` (origin `task`), same id and text; sometimes without the steer; for a moment at the end of a growing log only the steer |
| F3 | `prompt.steered` carries one `promptIds` entry equal to `messageId`, and no origin |
| F4 | `append_message` with origin `injection` carries no id; `cron_job` is prompt + append with an id |
| F5 | honest records that carry an id and are no message: `prompt.completed` (`promptId`) and `context.append_loop_event`/`step.end` (`event.messageId`); a tool call's arguments may contain any word, so nothing below `event.args`, `event.display` or a tool result is looked at |
| F6 | every part is `{type: text, text}`; `append_message` may carry `meta` beside them; the time is an integer |
| F7 | the older format has `turn.steer` (origin, input, no id) and `turn.prompt` without an id |

`read(path)` returns a `Log`: the records as read (position, object, line hash),
one `Message` per id of every user message — position, ids, kind, origin,
trigger, the identity hash of its content and its time — the `problems` of single
records (named, never fatal, never their text), the `activations` and the
`turns`. The capture and the coverage both use this list; neither parses the log
itself. The **file** is the only thing that refuses: missing, locked, not UTF-8,
a middle line that is no JSON, a half last line, empty.

A `task:` steer whose notice (same id, same hash, origin `task`) is not in the
log yet is `pending_notice` while the log grows and a message once it is final:
the capture stores nothing for it until then, and the pass says it is pending.
"""
import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import sweeper

UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"
#: The record types that carry a message.
MESSAGE_TYPES = ("turn.prompt", "prompt.steered", "context.append_message",
                 "turn.steer")
#: The host's own origins: a record of one of these is not a person's message.
HOST_ORIGINS = ("injection", "task", "cron_job", "skill_activation",
                "system_trigger")
ACTIVATION = "skill_activation"
#: A type may carry these exact fields and still be no message (F5).
EXEMPT_FIELDS = {
    "prompt.completed": (((None,), "promptId"),),
    "context.append_loop_event": ((("event",), "messageId"),),
}
#: Never inspected below these names (F5).
UNSEEN = ("args", "display", "result", "arguments")
MAX_TIME_MS = 4102444800000
REFUSALS = ("log_missing", "log_empty", "log_unreadable", "log_truncated",
            "log_locked", "log_refused")


class LogRefused(RuntimeError):
    """The file cannot be trusted; one record never raises."""

    def __init__(self, code, detail=None):
        if code not in REFUSALS:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.code = code
        self.detail = detail
        super().__init__(f"host_log refused: {code}"
                         + (f": {detail}" if detail else ""))


@dataclass(frozen=True)
class Message:
    position: int
    ids: tuple
    kind: str
    origin: Optional[str]
    trigger: Optional[str]
    text: str
    extra: str
    hash: str
    at_ms: Optional[int]
    line_hash: str = ""
    turn: Optional[int] = None


@dataclass
class Log:
    path: str
    sha256: str
    bytes: int
    records: List[Tuple[int, Dict[str, Any], str]] = field(default_factory=list)
    messages: List[Message] = field(default_factory=list)
    problems: List[Dict[str, Any]] = field(default_factory=list)
    activations: int = 0
    turns: List[Dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# The file.
# ---------------------------------------------------------------------------

def _reparse_component(path):
    for item in [path] + list(path.parents):
        if sweeper.is_reparse_point(item):
            return item
    return None


def read_bytes(path):
    path = Path(path)
    if not os.path.exists(sweeper.extended_path(path)):
        raise LogRefused("log_missing", str(path))
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        raise LogRefused("log_refused",
                         f"{component} is a reparse point and is not followed")
    try:
        with open(sweeper.extended_path(path), "rb") as stream:
            raw = stream.read()
    except PermissionError:
        raise LogRefused("log_locked", str(path)) from None
    except OSError as exc:
        raise LogRefused("log_unreadable", f"{path}: {type(exc).__name__}") \
            from None
    if not raw:
        raise LogRefused("log_empty", str(path))
    return raw


def _records(raw, path):
    try:
        body = raw.decode("utf-8")
    except UnicodeError as exc:
        raise LogRefused("log_unreadable", f"{path}: {type(exc).__name__}") \
            from None
    if body.startswith("\ufeff"):
        body = body[1:]
    lines = body.split("\n")
    newline_ended = raw.endswith(b"\n")
    out = []
    last = len(lines) - 1
    for index, line in enumerate(lines):
        if line.endswith("\r"):
            line = line[:-1]
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if index == last and not newline_ended:
                raise LogRefused("log_truncated",
                                 f"{path}[{index + 1}]: a half last line") \
                    from None
            raise LogRefused("log_unreadable",
                             f"{path}[{index + 1}]: not JSON") from None
        if not isinstance(record, dict):
            raise LogRefused("log_unreadable",
                             f"{path}[{index + 1}]: a line that is not an object") \
                from None
        out.append((index + 1, record,
                    hashlib.sha256(line.encode("utf-8", "surrogatepass")
                                   ).hexdigest()))
    if not out:
        raise LogRefused("log_empty", str(path))
    return out


# ---------------------------------------------------------------------------
# The content.
# ---------------------------------------------------------------------------

def content_of(parts):
    """`(text, extra)`: the text of the parts and the canonical non-text rest."""
    if isinstance(parts, str):
        return parts, ""
    if parts is None:
        return "", ""
    if not isinstance(parts, list):
        raise ValueError("content that is not a string or a list")
    text, extra = [], []
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("a content part that is not an object")
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            text.append(part["text"])
        else:
            extra.append(json.dumps(part, sort_keys=True, ensure_ascii=False))
    return "".join(text), "\x00".join(extra)


def identity(text, extra):
    material = text if not extra else text + "\x01" + extra
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


# ---------------------------------------------------------------------------
# One record.
# ---------------------------------------------------------------------------

class _Bad(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _origin(record):
    origin = record.get("origin")
    if origin is None:
        return None
    if not isinstance(origin, dict):
        raise _Bad("malformed-origin")
    return origin.get("kind")


def _ids(record):
    """Every id a message record carries; every promptIds entry counts (F3)."""
    kind = record.get("type")
    out = []
    if kind == "turn.prompt":
        if record.get("promptId") is not None:
            out.append(_id(record.get("promptId")))
    elif kind == "prompt.steered":
        if record.get("messageId") is not None:
            out.append(_id(record.get("messageId")))
        listed = record.get("promptIds")
        if listed is not None:
            if not isinstance(listed, list):
                raise _Bad("malformed-id")
            for one in listed:
                value = _id(one)
                if value not in out:
                    out.append(value)
    elif kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            raise _Bad("no-message-object")
        if message.get("id") is not None:
            out.append(_id(message.get("id")))
    return out


def _id(value):
    if not isinstance(value, str) or not value.strip():
        raise _Bad("malformed-id")
    return value


def _time(record):
    value = record.get("time")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Bad("malformed-time")
    if isinstance(value, float) and not math.isfinite(value):
        raise _Bad("malformed-time")
    if value < 0 or value > MAX_TIME_MS:
        raise _Bad("malformed-time")
    return value


#: The scopes a message field is looked in: the record, `message`, `event`, and
#: `event.message` (never `event.args`, `event.display` or a tool result, F5).
SCOPES = ((None,), ("message",), ("event",), ("event", "message"))


def _scope_of(record, path):
    scope = record
    for name in path:
        if name is None:
            continue
        if not isinstance(scope, dict):
            return None
        scope = scope.get(name)
    return scope if isinstance(scope, dict) else None


def message_fields(record):
    """Every message-ish field of the record, as `(scope path, field)`."""
    out = []
    for path in SCOPES:
        scope = _scope_of(record, path)
        if scope is None:
            continue
        role = scope.get("role")
        if isinstance(role, str) and role.casefold() == "user":
            out.append((path, "role"))
        origin = scope.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "user":
            out.append((path, "origin"))
        for key in ("promptId", "promptIds", "messageId"):
            if scope.get(key) is not None:
                out.append((path, key))
    return out


def looks_like_message(record):
    """The first message-ish field, or None."""
    found = message_fields(record)
    return found[0] if found else None


def _exempt(record):
    """True only when **every** message field is one the facts allow (F5)."""
    allowed = EXEMPT_FIELDS.get(record.get("type"))
    if not allowed:
        return False
    fields = message_fields(record)
    return bool(fields) and all(field in allowed for field in fields)


def _notices(records):
    """`{(id, hash)}` of the host's own notice records (F2)."""
    out = set()
    for position, record, _ in records:
        if record.get("type") not in ("turn.prompt", "context.append_message"):
            continue
        try:
            origin = _origin(record if record.get("type") == "turn.prompt"
                             else record.get("message") or {})
        except _Bad:
            continue
        if origin != "task":
            continue
        try:
            ids = _ids(record)
        except _Bad:
            continue
        text, extra = _content(record, record.get("type"))
        digest = identity(text, extra)
        for one in ids:
            out.add((one, digest))
    return out


def _content(record, kind):
    try:
        if kind == "turn.prompt" or kind == "turn.steer":
            return content_of(record.get("input"))
        if kind == "prompt.steered":
            return content_of(record.get("content"))
        message = record.get("message")
        return content_of(message.get("content")
                          if isinstance(message, dict) else None)
    except ValueError:
        raise _Bad("malformed-content") from None


def _one_message(record, position, notices, final, line_hash, turn=None,
                 problems=None):
    """`Message` or None; raises `_Bad` for a record it cannot read."""
    kind = record.get("type")
    trigger = record.get("trigger")
    if kind == "turn.prompt":
        origin = _origin(record)
        if origin in HOST_ORIGINS:
            return None
        ids = _ids(record)
        text, extra = _content(record, kind)
        return Message(position, tuple(ids), kind, origin, trigger, text, extra,
                       identity(text, extra), _time(record), line_hash, turn)
    if kind == "prompt.steered":
        ids = _ids(record)
        text, extra = _content(record, kind)
        digest = identity(text, extra)
        known = {notice for notice, _ in notices}
        pending = [one for one in ids if one.startswith("task:")
                   and one not in known]
        kept = [one for one in ids if (one, digest) not in notices]
        if pending and not final:
            kept = [one for one in kept if one not in pending]
            if problems is not None:
                problems.append({"position": position, "type": kind,
                                 "reason": "pending-notice",
                                 "line_hash": line_hash})
        if not kept:
            return None
        return Message(position, tuple(kept), kind, "user", trigger, text, extra,
                       digest, _time(record), line_hash, turn)
    if kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            raise _Bad("no-message-object")
        origin = _origin(message)
        role = message.get("role")
        if not isinstance(role, str) or not role.strip():
            raise _Bad("missing-role")
        if role.casefold() != "user":
            return None
        if origin in HOST_ORIGINS:
            return None
        ids = _ids(record)
        text, extra = _content(record, kind)
        return Message(position, tuple(ids), kind, origin, trigger, text, extra,
                       identity(text, extra), _time(record), line_hash, turn)
    if kind == "turn.steer":
        origin = _origin(record)
        if origin in HOST_ORIGINS:
            return None
        text, extra = _content(record, kind)
        return Message(position, (), kind, origin, trigger, text, extra,
                       identity(text, extra), _time(record), line_hash, turn)
    return None


def _turns(records):
    """One row per turn: when it opened, how it ended, its steps (F6)."""
    turns: Dict[str, Dict[str, Any]] = {}
    order = []
    for position, record, _ in records:
        kind = record.get("type")
        if kind not in ("turn.prompt", "turn.ended"):
            continue
        turn_id = record.get("turnId")
        if isinstance(turn_id, bool) or not isinstance(turn_id, int):
            continue
        key = str(turn_id)
        if key not in turns:
            turns[key] = {"turn_id": key, "agent_id": record.get("agentId"),
                          "opened_at": None, "closed_at": None,
                          "outcome": None, "steps": None}
            order.append(key)
        row = turns[key]
        try:
            at = _time(record)
        except _Bad:
            at = None
        if kind == "turn.prompt":
            row["opened_at"] = at
        else:
            row["closed_at"] = at
            row["outcome"] = {"completed": "completed",
                              "cancelled": "cancelled",
                              "failed": "failed"}.get(record.get("reason"),
                                                      "unknown")
            steps = record.get("steps")
            row["steps"] = steps if isinstance(steps, int) \
                and not isinstance(steps, bool) else None
    return [turns[key] for key in order]


def _activation(record):
    try:
        if record.get("type") == "turn.prompt":
            return _origin(record) == ACTIVATION
        if record.get("type") == "context.append_message":
            message = record.get("message")
            return isinstance(message, dict) and _origin(message) == ACTIVATION
    except _Bad:
        return False
    return False


def read(path, *, final=False):
    """The whole log as `Log`; a bad record is a problem, the file a refusal."""
    path = Path(path)
    raw = read_bytes(path)
    records = _records(raw, path)
    notices = _notices(records)
    log = Log(path=str(path), sha256=hashlib.sha256(raw).hexdigest(),
              bytes=len(raw), records=records, turns=_turns(records))
    turn = None
    for position, record, line_hash in records:
        kind = record.get("type")
        if kind == "turn.prompt":
            value = record.get("turnId")
            if isinstance(value, int) and not isinstance(value, bool):
                turn = value
        if _activation(record):
            log.activations += 1
        try:
            message = _one_message(record, position, notices, final, line_hash,
                                   turn, log.problems)
        except _Bad as exc:
            log.problems.append({"position": position, "type": str(kind),
                                 "reason": exc.reason, "line_hash": line_hash})
            continue
        if message is not None:
            log.messages.append(message)
            continue
        if kind not in MESSAGE_TYPES and looks_like_message(record) \
                and not _exempt(record):
            log.problems.append({"position": position, "type": str(kind),
                                 "reason": "unknown-shape",
                                 "line_hash": line_hash})
    return log


def ids_of(record):
    """The ids a message record carries, or () for one that cannot be read."""
    try:
        return tuple(_ids(record))
    except _Bad:
        return ()


def time_of(record):
    """The record's epoch milliseconds, or None when it carries none or a bad one."""
    try:
        return _time(record)
    except _Bad:
        return None


def at_ms_to_iso(milliseconds):
    if milliseconds is None:
        return None
    return datetime.fromtimestamp(int(milliseconds // 1000),
                                  timezone.utc).strftime(UTC_FORMAT)
