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
records (named, never fatal, never their text), the `activations`, the `turns`,
the notice keys `(id, hash)` and, per id and hash, the `uses` (how many records
of each kind). The capture and the coverage both use this list; neither parses
the log itself. The **file** is the only thing that refuses: missing, locked, not
UTF-8, a middle line that is no JSON, a half last line, empty. A JSON line
nested too deeply is a problem of that record (`unreadable-json`), not a refusal.

**One use, one rule.** `first_use` is here once: one `turn.prompt`, one
`prompt.steered` and one `append_message` with the same id and hash are one use,
in any order; a second record of a kind is a second use. The capture and the
coverage both call it, so they answer alike.

A `task:` steer whose notice (same id, same hash, origin `task`) is not in the
log yet is `pending_notice` while the log grows and a message once it is final:
the capture stores nothing for it until then, and the pass says it is pending.
An id the store cannot hold (a lone surrogate) and an integer outside SQLite's
64-bit range are named, never stored.
"""
import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import half_line
import sweeper

UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"
#: The one spelling of a stored time: UTC, written with its zone.
UTC_ZONE_FORMAT = "%Y-%m-%dT%H:%M:%S+00:00"
#: The record types that carry a message.
MESSAGE_TYPES = ("turn.prompt", "prompt.steered", "context.append_message",
                 "turn.steer")
#: The kinds one message is written as: one of each is one use (R5).
USE_KINDS = ("turn.prompt", "prompt.steered", "context.append_message")
#: The host's own origins: a record of one of these is not a person's message.
HOST_ORIGINS = ("injection", "task", "cron_job", "skill_activation",
                "system_trigger")
ACTIVATION = "skill_activation"
#: A type may carry these exact fields and still be no message (F5).
EXEMPT_FIELDS = {
    "prompt.completed": (((None,), "promptId"),),
    "context.append_loop_event": ((("event",), "messageId"),),
}
MAX_TIME_MS = 4102444800000
#: The range of a SQLite INTEGER: a value outside it is named, never stored.
INT64_MIN, INT64_MAX = -2 ** 63, 2 ** 63 - 1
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
    notices: set = field(default_factory=set)
    uses: Dict[Tuple[str, str], Dict[str, int]] = field(default_factory=dict)
    #: The hash of the half last line `half_ok` dropped, or "".
    half_last_line: str = ""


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


def _records(raw, path, half_ok=False):
    usable, dropped = half_line.split(raw, half_ok)
    half = hashlib.sha256(dropped).hexdigest() if dropped else ""
    if not usable.strip() and raw.strip():
        return [], half               # a file whose only line is half: no records
    try:
        body = usable.decode("utf-8")
    except UnicodeError as exc:
        raise LogRefused("log_unreadable", f"{path}: {type(exc).__name__}") \
            from None
    if body.startswith("\ufeff"):
        body = body[1:]
    lines = body.split("\n")
    newline_ended = usable.endswith(b"\n")
    out = []
    last = len(lines) - 1
    for index, line in enumerate(lines):
        if line.endswith("\r"):
            line = line[:-1]
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except RecursionError:
            out.append((index + 1, None,
                        hashlib.sha256(line.encode("utf-8", "surrogatepass")
                                       ).hexdigest()))
            continue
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
    return out, half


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


def parse_time(value):
    """A zoned time as an aware UTC `datetime`, or None.

    This is the one place a stored or given time is read: a trailing `Z` is a
    zone (Python 3.10 alone does not read it), and a time without a zone is None
    — it attributes nothing and `record_prompt` refuses it. A time whose UTC
    form falls outside the datetime range is None, not an overflow.
    """
    parsed = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed is None or parsed.tzinfo is None:
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def first_use(kinds):
    """One of each of the host's kinds for one id and hash is one use (R5).

    `kinds` is the list of record kinds or the `{kind: count}` table. A second
    record of a kind is a second use; a kind the host does not write for a
    message is never one use either.
    """
    if isinstance(kinds, dict):
        counts = dict(kinds)
    else:
        counts = {}
        for kind in kinds or ():
            counts[kind] = counts.get(kind, 0) + 1
    if any(kind not in USE_KINDS for kind in counts):
        return False
    return bool(counts) and all(count == 1 for count in counts.values())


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
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _Bad("id-not-storable") from None
    return value


def storable_text(value):
    """Can a store hold this string as TEXT exactly as it is?"""
    return isinstance(value, str) and _storable_text(value)


def _storable_text(value):
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def storable_int(value):
    """Can a store hold this value as a SQLite INTEGER exactly as it is?"""
    return (isinstance(value, int) and not isinstance(value, bool)
            and INT64_MIN <= value <= INT64_MAX)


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
    kind = record.get("type")
    allowed = EXEMPT_FIELDS.get(kind) if isinstance(kind, str) else None
    if not allowed:
        return False
    fields = message_fields(record)
    return bool(fields) and all(field in allowed for field in fields)


def _notices_of(record):
    """`((id, hash), ...)` of one cross-session notice record (F2)."""
    kind = record.get("type")
    if kind == "turn.prompt":
        scope = record
    elif kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            return ()            # the message pass names this record
        scope = message
    else:
        return ()
    if _origin(scope) != "task":
        return ()
    ids = _ids(record)
    text, extra = _content(record, kind)
    digest = identity(text, extra)
    return tuple((one, digest) for one in ids)


def _reason_of(exc):
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str) and reason:
        return reason
    return "unreadable-" + type(exc).__name__.lower()


def _type_text(value):
    return str(value)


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
                 named=None):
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
            if named is not None:
                named(position, record, "pending-notice", line_hash)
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


def _turns(records, named=None):
    """One row per turn: when it opened, how it ended, its steps (F6).

    One record's bad value never stops the walk: it is named and that record's
    part is left out; a turn with no end is `open` (an honest log says so).
    """
    turns: Dict[str, Dict[str, Any]] = {}
    order = []
    for position, record, line_hash in records:
        if record is None:
            continue
        try:
            row = _one_turn(turns, order, record, position, line_hash)
        except _Bad as exc:
            if named is not None:
                named(position, record, exc.reason, line_hash)
            continue
        except Exception as exc:
            if named is not None:
                named(position, record, _reason_of(exc), line_hash)
            continue
        if row is not None and row["closed_at"] is None:
            row["outcome"] = "open"
    return [turns[key] for key in order]


def _one_turn(turns, order, record, position, line_hash):
    kind = record.get("type")
    if kind not in ("turn.prompt", "turn.ended"):
        return None
    turn_id = record.get("turnId")
    if isinstance(turn_id, bool) or not isinstance(turn_id, int):
        return None
    if not storable_int(turn_id):
        raise _Bad("turn-not-storable")
    agent = record.get("agentId")
    if agent is not None and not isinstance(agent, str):
        raise _Bad("malformed-agent")
    if agent is not None and not _storable_text(agent):
        raise _Bad("agent-not-storable")
    key = str(turn_id)
    if key not in turns:
        turns[key] = {"turn_id": key, "agent_id": agent,
                      "opened_at": None, "closed_at": None,
                      "outcome": None, "steps": None}
        order.append(key)
    row = turns[key]
    row["position"] = position
    row["line_hash"] = line_hash
    row["type"] = kind

    try:
        at = _time(record)
    except _Bad:
        at = None
    if kind == "turn.prompt":
        row["opened_at"] = at
        return row
    row["closed_at"] = at
    reason = record.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise _Bad("malformed-reason")
    row["outcome"] = {"completed": "completed",
                      "cancelled": "cancelled",
                      "failed": "failed"}.get(reason, "unknown")
    steps = record.get("steps")
    if steps is not None:
        if isinstance(steps, bool) or not isinstance(steps, int):
            raise _Bad("malformed-steps")
        if steps < 0:
            raise _Bad("malformed-steps")
        if not storable_int(steps):
            raise _Bad("steps-not-storable")
        row["steps"] = steps
    return row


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


def read(path, *, final=False, half_ok=False):
    """The whole log as `Log`; a bad record is a problem, the file a refusal.

    `half_ok` reads a file whose last line was cut up to its last full line; a
    live log that is closed is read without it. `Log.half_last_line` is the hash
    of the half line `half_ok` left, so a caller can name it.
    """
    path = Path(path)
    raw = read_bytes(path)
    records, half = _records(raw, path, half_ok)
    log = Log(path=str(path), sha256=hashlib.sha256(raw).hexdigest(),
              bytes=len(raw), records=records, half_last_line=half)
    problems: Dict[int, Dict[str, Any]] = {}

    def named(position, record, reason, line_hash):
        problems.setdefault(position, {"position": position,
                                       "type": _type_text(record.get("type")),
                                       "reason": reason,
                                       "line_hash": line_hash})

    notices = set()
    for position, record, line_hash in records:
        if record is None:
            named(position, {"type": ""}, "unreadable-json", line_hash)
            continue
        try:
            notices.update(_notices_of(record))
        except _Bad as exc:
            named(position, record, exc.reason, line_hash)
        except Exception as exc:
            named(position, record, _reason_of(exc), line_hash)

    turn = None
    for position, record, line_hash in records:
        if record is None:
            continue
        try:
            kind = record.get("type")
            if kind == "turn.prompt":
                value = record.get("turnId")
                if storable_int(value):
                    turn = value
            if _activation(record):
                log.activations += 1
            message = _one_message(record, position, notices, final, line_hash,
                                   turn, named)
        except _Bad as exc:
            named(position, record, exc.reason, line_hash)
            continue
        except Exception as exc:
            named(position, record, _reason_of(exc), line_hash)
            continue
        if message is not None:
            log.messages.append(message)
            for msg_id in message.ids:
                counts = log.uses.setdefault((msg_id, message.hash), {})
                counts[message.kind] = counts.get(message.kind, 0) + 1
            continue
        try:
            if kind not in MESSAGE_TYPES and looks_like_message(record) \
                    and not _exempt(record):
                named(position, record, "unknown-shape", line_hash)
        except Exception as exc:
            named(position, record, _reason_of(exc), line_hash)
    log.turns = _turns(records, named)
    log.notices = notices
    log.problems = [problems[position] for position in sorted(problems)]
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
