#!/usr/bin/env python3
"""owner_input — the LED-6 capture of user input into the session's `trace.db`.

Every user message of a host session becomes one `owner_messages` row: its id,
its time, the turn it arrived in, the **identity hash** of its content (never the
text), the prompt id it carries and its attribution. A message delivered in the
middle of a turn is its own row: a `prompt.steered` and a `context.append_message`
are read beside `turn.prompt`, and a steer's turn position is the turn it
preempted (S3's measured wire: a steer ends the running turn at its next step and
opens the next one).

**Shapes.** Only three record types carry a message: `turn.prompt`,
`prompt.steered`, `context.append_message`. The other types that legitimately carry a role or a message/prompt id and are no message
(`context.append_loop_event` for tool calls, results and content parts; `prompt.aborted`; `prompt.removed`;
the turn, interruption and hook records; and the host's own bookkeeping events)
are listed in `NOT_MESSAGE_TYPES`, read from
`harnesses/kimi-code/replay/behaviour/*.json` and
`harnesses/kimi-code/replay/kimi_wire_projection.py`.

**One record never stops the session.** A record of an unknown type that carries
a message field, an append with no role or no message object, and a malformed
origin, content, id or time are each **named** in the result (`problems`:
position, type, reason, the hash of its line — never its text) and the walk goes
on; every other message is stored, and the count reports the problem so the pass
is incomplete. The session is refused only when the **file** cannot be trusted: a
missing or locked log, bytes that are not UTF-8, a middle line that is no JSON, a
half last line, or one that is empty. The same record gives the same answer on a
repeat, because the answer is read from the line.

**Identity and attribution.** The hash covers the whole content: a string is
hashed as itself, text parts are joined, and any part that is not text is
canonicalised beside them, so two messages that differ only by an image are two
messages. A message with any non-text part is never `governor` by its text.
Attribution is a closed rule, per distinct `(id, identity hash)`:

1. the id is recorded in `governor_prompts` for **this** session, the record's
   `at` is not later than the message (whole seconds), the identity is the
   recorded text, and this is the id's first use -> `governor`;
2. otherwise, when the id is recorded, -> `unattributed` (R24: a prompt id counts
   once);
3. the id is in the caller's second source (`owners=`) -> `owner`;
4. otherwise -> `unattributed`, never `owner`: every lane can read the host token,
   so nothing but a second source makes a message the owner's (R21).

*First use* is the host's own pair of record kinds for one message — one prompt
entry (`turn.prompt`/`prompt.steered`) and at most one `context.append_message`
copy, each once. Any other combination, a kind repeated included, is a second
use: a lane that copies an id **and** its text produces exactly that shape and
the log cannot tell the two apart, so the answer is `unattributed`.

**A repeat.** A second capture compares a stored row on **session and hash**. The
attribution may move only `unattributed -> owner` (the second source arrived) and
`governor -> unattributed` (a second use, other text, a later record or no time),
each with a `host_events` row whose `ref` names the reason; it never moves towards
`governor`. A record without a time keeps the stored one. Everything the decision
depends on is read inside the `BEGIN IMMEDIATE` unit, once per capture (a set of
ids and events), so a capture is linear in the log.

A user message that carries no id is **reported, never skipped**: it cannot be
stored under an invented id, so every other message is stored and it is named in
the result (`without_id`: position, time, text hash). A `skill_activation` origin
is counted as `host_activation` and stored nowhere (the lead asks the host's code
later). `record_prompt` is the governor's moment *before* it sends;
`mark_unread` records a pass's reason on a message it did not read.

PARTIAL: the caller is the governor's session path (S7a). Python 3.10, stdlib only.
"""
import hashlib
import json
import math
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

import interfaces as ifc
import sweeper

INTERFACE = "OwnerInput"
UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"
SOURCE = "host_log"
PROMPT_KINDS = ("prompt", "steer")
#: The host's own origins: not a person's message.
HOST_ORIGINS = ("injection", "task", "cron_job", "skill_activation",
                "system_trigger")
ACTIVATION = "skill_activation"
#: The three record types that carry a message (a person's or the governor's).
MESSAGE_TYPES = ("turn.prompt", "prompt.steered", "context.append_message")
PROMPT_TYPES = ("turn.prompt", "prompt.steered")
APPEND_TYPE = "context.append_message"
#: Record types that legitimately carry a role or a message/prompt id and are no
#: message. The list comes from the replay corpus (`harnesses/kimi-code/replay/
#: behaviour/*.json`: tool_call, tool_result, agent_text, turn_ended, turn_cancel,
#: prompt_aborted, interruption_recorded, prompt_removed, hook_summary,
#: owner_queued) and from the projection adapter (`replay/kimi_wire_projection.py`:
#: the wire types it deliberately does not project).
NOT_MESSAGE_TYPES = (
    "context.append_loop_event", "prompt.aborted", "prompt.removed",
    "prompt.queued", "prompt.submitted_failed", "turn.begin", "turn.cancel",
    "turn.ended", "step.begin", "step.end", "interruptionReminder.recorded",
    "hook.summary", "hook.finished", "metadata", "usage.record",
    "file_history.snapshot", "file_history.restore", "tool.discovered",
    "session.updated",
)
#: Milliseconds this side of 2100-01-01: beyond it is not a time.
MAX_TIME_MS = 4102444800000
#: Codes this module names itself; `interfaces.CODES` is used where one fits.
REFUSALS = ("log_missing", "log_empty", "log_unreadable", "log_truncated",
            "log_locked", "log_refused")


class CaptureRefused(RuntimeError):
    """A named refusal: a code, the call, and a detail a caller can act on."""

    def __init__(self, code, call=None, detail=None):
        if code not in ifc.CODES and code not in REFUSALS:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.code = code
        self.call = call
        self.detail = detail
        super().__init__(f"{INTERFACE} refused: {code}"
                         + (f" ({call})" if call else "")
                         + (f": {detail}" if detail else ""))


class _Bad(Exception):
    """One record the capture cannot read; named in the result, never fatal."""

    def __init__(self, reason, detail=None):
        self.reason = reason
        self.detail = detail
        super().__init__(reason + (f": {detail}" if detail else ""))


def _store_refusal(call, error):
    """A raw sqlite error, said in words a caller can act on."""
    if isinstance(error, sqlite3.ProgrammingError):
        return CaptureRefused(ifc.ARGUMENT_MISSING, call,
                              "the connection is closed or cannot be used")
    text = str(error).lower()
    if "locked" in text or "busy" in text:
        return CaptureRefused(ifc.LOCK_HELD, call, str(error))
    if "no such table" in text or "no such column" in text:
        return CaptureRefused(ifc.SCHEMA_REFUSED, call, str(error))
    if isinstance(error, sqlite3.IntegrityError):
        return CaptureRefused(ifc.REQUEST_ID_REUSED, call, str(error))
    return CaptureRefused(ifc.SCHEMA_REFUSED, call, str(error))


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise CaptureRefused(ifc.ARGUMENT_MISSING, call, f"no {name}")
    return value


def _now(at=None):
    return at or datetime.now(timezone.utc).strftime(UTC_FORMAT)


def _time_ms(value, call, position=None):
    """The log's epoch milliseconds, or `_Bad`; None when absent."""
    if value is None:
        return None
    where = f" at record {position}" if position is not None else ""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Bad("malformed-time", f"a time that is not a number{where}")
    if isinstance(value, float) and not math.isfinite(value):
        raise _Bad("malformed-time", f"a time that is not finite{where}")
    if value < 0 or value > MAX_TIME_MS:
        raise _Bad("malformed-time", f"a time outside 1970..2100{where}")
    return value


def _event_time(record):
    """A time for a turn or event row: a bad one is named in the problems, not here."""
    try:
        return _time_ms(record.get("time"), "capture")
    except _Bad:
        return None


def _seconds(milliseconds):
    return int(milliseconds // 1000)


def _iso(milliseconds, fallback):
    if milliseconds is None:
        return fallback
    return datetime.fromtimestamp(_seconds(milliseconds),
                                  timezone.utc).strftime(UTC_FORMAT)


def _whole(value):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _message_hash(text, extra):
    """The identity of one message: its text, plus what is not text.

    A text-only message hashes as its text, so it can be compared with the
    governor's recorded text hash; anything else carries a separator and the
    canonical form of the non-text parts.
    """
    material = text if not extra else text + "\x01" + extra
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


def text_hash(text):
    """One hash for one text: the spelling the governor records."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def content_of(content, call="capture", position=None):
    """`(text, extra)`: the text of the parts and the canonical non-text rest."""
    if isinstance(content, str):
        return content, ""
    where = f" at record {position}" if position is not None else ""
    if content is None:
        return "", ""
    if not isinstance(content, list):
        raise _Bad("malformed-content", f"content that is neither a string nor a "
                                        f"list{where}")
    text, extra = [], []
    for part in content:
        if not isinstance(part, dict):
            raise _Bad("malformed-content", f"a content part that is not an "
                                            f"object{where}")
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            text.append(part["text"])
        else:
            extra.append(json.dumps(part, sort_keys=True, ensure_ascii=False))
    return "".join(text), "\x00".join(extra)


def _origin(record, call="capture", position=None):
    """The origin kind, or `_Bad` for an origin that is not an object."""
    origin = record.get("origin")
    if origin is None:
        return None
    if not isinstance(origin, dict):
        raise _Bad("malformed-origin",
                   f"an origin that is not an object at record {position}")
    return origin.get("kind")


def _id(value, field, position):
    if not isinstance(value, str) or not value.strip():
        raise _Bad("malformed-id",
                   f"{field} is not a non-empty string at record {position}")
    return value


def _reparse_component(path):
    for item in [path] + list(path.parents):
        if sweeper.is_reparse_point(item):
            return item
    return None


def _lines(raw, call):
    """Split on "\\n" only, tolerate a trailing "\\r", and name a half last line."""
    body = raw.decode("utf-8")
    if body.startswith("\ufeff"):
        body = body[1:]
    lines = body.split("\n")
    out = []
    for number, line in enumerate(lines, 1):
        if line.endswith("\r"):
            line = line[:-1]
        out.append((number, line))
    return out, raw.endswith(b"\n")


def _raw_records(path, call="capture"):
    """Every JSON object of the log with its position, or a named refusal."""
    path = Path(path)
    native = sweeper.extended_path(path)
    if not os.path.exists(native):
        raise CaptureRefused("log_missing", call, str(path))
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        raise CaptureRefused("log_refused", call,
                             f"{component} is a reparse point and is not followed")
    try:
        with open(native, "rb") as stream:
            raw = stream.read()
    except PermissionError:
        raise CaptureRefused("log_locked", call, str(path)) from None
    except OSError as exc:
        raise CaptureRefused("log_unreadable", call,
                             f"{path}: {type(exc).__name__}") from None
    if not raw:
        raise CaptureRefused("log_empty", call, str(path))
    try:
        lines, newline_ended = _lines(raw, call)
    except UnicodeError as exc:
        raise CaptureRefused("log_unreadable", call,
                             f"{path}: {type(exc).__name__}") from None
    records = []
    last = len(lines) - 1
    for index, (number, line) in enumerate(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if index == last and not newline_ended:
                raise CaptureRefused("log_truncated", call,
                                     f"{path}[{number}]: a half last line") \
                    from None
            raise CaptureRefused("log_unreadable", call,
                                 f"{path}[{number}]: not JSON") from None
        if not isinstance(record, dict):
            raise CaptureRefused("log_unreadable", call,
                                 f"{path}[{number}]: a line that is not an object") \
                from None
        digest = hashlib.sha256(line.encode("utf-8", "surrogatepass")).hexdigest()
        records.append((number, record, digest))
    if not records:
        raise CaptureRefused("log_empty", call, str(path))
    return records


def _record_ids(record, call="capture", position=None):
    """Every id a message record carries: messageId first, then promptIds."""
    kind = record.get("type")
    ids = []
    if kind == "turn.prompt":
        if record.get("promptId") is not None:
            ids.append(_id(record.get("promptId"), "promptId", position))
    elif kind == "prompt.steered":
        if record.get("messageId") is not None:
            ids.append(_id(record.get("messageId"), "messageId", position))
        listed = record.get("promptIds")
        if listed is not None:
            if not isinstance(listed, list):
                raise _Bad("malformed-id", "promptIds is not a list")
            for one in listed:
                value = _id(one, "a promptIds entry", position)
                if value not in ids:
                    ids.append(value)
    elif kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            raise _Bad("no-message-object", "an append_message without a message")
        if message.get("id") is not None:
            ids.append(_id(message.get("id"), "message.id", position))
    return ids


def _message_id(record):
    try:
        ids = _record_ids(record, "capture", 0)
    except (_Bad, CaptureRefused):
        return None
    return ids[0] if ids else None


def _task_ids(records):
    """The ids of the host's own notices: a prompt or append whose origin is task."""
    out = set()
    for position, record, _ in records:
        if record.get("type") not in (PROMPT_TYPES + (APPEND_TYPE,)):
            continue
        try:
            origin = _origin(record, position=position)
        except (_Bad, CaptureRefused):
            continue
        if origin != "task":
            continue
        try:
            out.update(_record_ids(record, "capture", position))
        except (_Bad, CaptureRefused):
            continue
    return out


def _task_name_present(msg_id, task_ids):
    """A `task:` id is a host notice only when the host's own record carries it."""
    return isinstance(msg_id, str) and msg_id.startswith("task:") \
        and msg_id in task_ids


def _carries_message_field(value, depth=0):
    """Any of role=user (folded), promptId, promptIds, messageId, at any depth."""
    if depth > 8:
        return False
    if isinstance(value, dict):
        role = value.get("role")
        if isinstance(role, str) and role.casefold() == "user":
            return True
        for key in ("promptId", "promptIds", "messageId"):
            if value.get(key) is not None:
                return True
        return any(_carries_message_field(item, depth + 1)
                   for item in value.values())
    if isinstance(value, list):
        return any(_carries_message_field(item, depth + 1) for item in value)
    return False


def _message_records(records):
    """Every user message of the log, and every record it cannot read.

    A problem of one record is named (`position`, `type`, `reason`, the hash of
    its line) and the walk goes on: an unknown shape or a malformed field in one
    line never loses the rest of the session. `records` is `(position, record,
    line_hash)`. A test replaces this function to simulate a capture whose parser
    misses a message: the independent count must then report the id as missing.
    """
    task_ids = _task_ids(records)
    out, problems = [], []
    turn = None
    for position, record, line_hash in records:
        kind = record.get("type")
        if kind == "turn.prompt":
            value = _whole(record.get("turnId"))
            if value is not None:
                turn = value
        try:
            item = _one_message(position, record, task_ids, turn)
        except _Bad as exc:
            problems.append({"position": position, "type": str(kind),
                             "reason": exc.reason,
                             "line_hash": line_hash})
            continue
        if item is not None:
            out.append(item)
    return out, problems


def _one_message(position, record, task_ids, turn):
    """One record as a message dict, None when it is no message, or `_Bad`."""
    kind = record.get("type")
    if kind == "turn.prompt":
        origin = _origin(record, position=position)
        if origin in HOST_ORIGINS:
            return None
        text, extra = content_of(record.get("input"), position=position)
        ids = _record_ids(record, position=position) or [None]
    elif kind == "prompt.steered":
        ids = _record_ids(record, position=position)
        if any(_task_name_present(one, task_ids) for one in ids):
            return None           # the host's own notice, placed by its record
        text, extra = content_of(record.get("content"), position=position)
        ids = ids or [None]
    elif kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            raise _Bad("no-message-object", "an append_message without a message")
        origin = _origin(message, position=position)
        role = message.get("role")
        if not isinstance(role, str) or not role.strip():
            raise _Bad("missing-role", "an append_message whose message has no role")
        if role.casefold() != "user":
            return None
        if origin in HOST_ORIGINS:
            return None           # the host's own text is not a person's
        text, extra = content_of(message.get("content"), position=position)
        ids = _record_ids(record, position=position) or [None]
    else:
        if kind not in NOT_MESSAGE_TYPES and _carries_message_field(record):
            raise _Bad("unknown-shape", "a record this capture does not know")
        return None
    return {"ids": ids, "text": text, "extra": extra,
            "hash": _message_hash(text, extra),
            "at_ms": _time_ms(record.get("time"), "capture", position),
            "turn": turn, "kind": kind, "position": position}


def _activations(records):
    """The owner's own slash-command activations: counted, stored nowhere."""
    count = 0
    for position, record, _ in records:
        kind = record.get("type")
        if kind == "turn.prompt":
            try:
                if _origin(record, position=position) == ACTIVATION:
                    count += 1
            except _Bad:
                continue
        elif kind == "context.append_message":
            message = record.get("message")
            if isinstance(message, dict) and _origin(

                    message, position=position) == ACTIVATION:
                count += 1
    return count


def _first_use(kinds):
    """True only for the host's prompt+append pair of one message (R24)."""
    prompts = [kind for kind in kinds if kind in PROMPT_TYPES]
    appends = [kind for kind in kinds if kind == APPEND_TYPE]
    return (len(prompts) == 1 and len(appends) <= 1
            and len(prompts) + len(appends) == len(kinds))


def _attribution(msg_id, digest, hashes, kinds, first_time_only, recorded,
                 owners, at_seconds):
    """`(attribution, reason)` — the closed rule of the module docstring."""
    if len(hashes) > 1:
        return "unattributed", "two-texts"
    if msg_id in recorded:
        recorded_hash, recorded_at = recorded[msg_id]
        if at_seconds is None:
            return "unattributed", "no-time"
        if recorded_at > at_seconds:
            return "unattributed", "recorded-later"
        if recorded_hash != digest:
            return "unattributed", "other-text"
        if not _first_use(kinds):
            return "unattributed", "not-first-use"
        return "governor", None
    if msg_id in owners:
        return "owner", None
    return "unattributed", "no-recorded-id" if first_time_only else None


def _write_turns(conn, session, records, stamp):
    changed = 0
    known = {row[0] for row in conn.execute("SELECT turn_id FROM turns")}
    for _, record, _ in records:
        kind = record.get("type")
        if kind == "turn.prompt":
            turn = _whole(record.get("turnId"))
            if turn is None:
                continue
            turn_id = str(turn)
            if turn_id in known:
                continue
            conn.execute(
                "INSERT INTO turns(turn_id, session_id, agent_id, opened_at, "
                "outcome) VALUES(?, ?, ?, ?, 'open')",
                (turn_id, session, record.get("agentId"),
                 _iso(_event_time(record), stamp)))
            known.add(turn_id)
            changed += 1
        elif kind == "turn.ended":
            turn = _whole(record.get("turnId"))
            if turn is None:
                continue
            turn_id = str(turn)
            outcome = {"completed": "completed", "cancelled": "cancelled",
                       "failed": "failed"}.get(record.get("reason"), "unknown")
            closed = _iso(_event_time(record), stamp)
            steps = _whole(record.get("steps"))
            if turn_id not in known:
                conn.execute(
                    "INSERT INTO turns(turn_id, session_id, agent_id, opened_at, "
                    "closed_at, outcome, steps) VALUES(?, ?, ?, NULL, ?, ?, ?)",
                    (turn_id, session, record.get("agentId"), closed, outcome,
                     steps))
                known.add(turn_id)
                changed += 1
            else:
                changed += conn.execute(
                    "UPDATE turns SET closed_at=?, outcome=?, steps=? "
                    "WHERE turn_id=? AND closed_at IS NULL",
                    (closed, outcome, steps, turn_id)).rowcount
    return changed


def _event_key(kind, message_id, payload, ref):
    return (kind, message_id or "", payload, ref or "")


def _write_event(conn, known, seq, record, kind, message_id, ref):
    payload = hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False, default=str).encode(
                       "utf-8", "surrogatepass")).hexdigest()
    key = _event_key(kind, message_id, payload, ref)
    if key in known:
        return seq
    seq += 1
    conn.execute(
        "INSERT INTO host_events(seq, at, kind, message_id, payload_hash, ref) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (seq, _iso(_event_time(record), _now()), kind,
         message_id, payload, ref))
    known.add(key)
    return seq


def _write_events(conn, records, stamp, known, seq):
    kinds = {"turn.prompt": "message", "prompt.steered": "steer",
             "context.append_message": "message", "turn.ended": "turn",
             "turn.cancel": "cancel"}
    for _, record, _ in records:
        kind = kinds.get(record.get("type"))
        if kind is None:
            continue
        message_id = _message_id(record)
        ref = None if record.get("turnId") is None else str(record.get("turnId"))
        seq = _write_event(conn, known, seq, record, kind, message_id, ref)
    return seq


def _rollback(conn):
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def record_prompt(conn, prompt_id, session_id, text, kind, *, at=None):
    """The governor's record of a prompt or steer it is about to send."""
    prompt = _text(prompt_id, "record_prompt", "prompt_id")
    session = _text(session_id, "record_prompt", "session_id")
    if kind not in PROMPT_KINDS:
        raise CaptureRefused(ifc.REQUEST_INVALID, "record_prompt",
                             f"kind is one of {PROMPT_KINDS}")
    digest = text_hash(_text(text, "record_prompt", "text"))
    stamp = _now(at)
    already = conflict = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT session_id, text_hash, kind FROM governor_prompts "
                "WHERE prompt_id=?", (prompt,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO governor_prompts(prompt_id, session_id, at, "
                    "text_hash, kind) VALUES(?, ?, ?, ?, ?)",
                    (prompt, session, stamp, digest, kind))
            elif (row["session_id"] == session and row["text_hash"] == digest
                  and row["kind"] == kind):
                already = True
            else:
                conflict = True
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("record_prompt", exc) from None
    if conflict:
        raise CaptureRefused(
            ifc.REQUEST_ID_REUSED, "record_prompt",
            f"{prompt} is recorded with another text, session or kind; a prompt "
            f"id is used once with the text it was given")
    return {"prompt_id": prompt, "already": already}


def _stored_rows(conn):
    return {row["message_id"]: dict(row) for row in
            conn.execute("SELECT * FROM owner_messages")}


def _stored_events(conn):
    return {(row["kind"], row["message_id"] or "", row["payload_hash"],
             row["ref"] or "") for row in
            conn.execute("SELECT kind, message_id, payload_hash, ref FROM "
                         "host_events")}


def _stored_prompts(conn, session):
    out = {}
    for row in conn.execute("SELECT prompt_id, text_hash, at FROM governor_prompts "
                            "WHERE session_id=?", (session,)):
        parsed = _parse_at(row["at"])
        out[row["prompt_id"]] = (row["text_hash"],
                                 MAX_TIME_MS if parsed is None else _seconds(parsed))
    return out


def _parse_at(value):
    """A stored UTC stamp in milliseconds; an unreadable one is never a time."""
    try:
        parsed = datetime.strptime(str(value), UTC_FORMAT).replace(
            tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return int(parsed.timestamp() * 1000)


def capture(conn, session_id, log_path, *, owners=(), at=None):
    """Read the log and write `owner_messages`, `turns` and `host_events`."""
    session = _text(session_id, "capture", "session_id")
    stamp = _now(at)
    second_source = set()
    for one in owners or ():
        second_source.add(_text(one, "capture", "an owner message id"))
    records = _raw_records(log_path)
    occurrences, problems = _message_records(records)
    activations = _activations(records)

    order, grouped, anonymous = [], {}, []
    for item in occurrences:
        present = [one for one in item["ids"] if one]
        if not present:
            anonymous.append({"position": item["position"],
                              "at": _iso(item["at_ms"], stamp),
                              "text_hash": item["hash"]})
            continue
        for msg_id in present:
            if msg_id not in grouped:
                grouped[msg_id] = {"first": item, "hashes": set(), "kinds": []}
                order.append(msg_id)
            grouped[msg_id]["hashes"].add(item["hash"])
            grouped[msg_id]["kinds"].append(item["kind"])

    added, skipped, moved = [], [], []
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            recorded = _stored_prompts(conn, session)
            stored = _stored_rows(conn)
            known_events = _stored_events(conn)
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM host_events"
                               ).fetchone()[0]
            for msg_id in order:
                entry = grouped[msg_id]
                item = entry["first"]
                prompt_id = msg_id if msg_id in recorded else None
                who, reason = _attribution(
                    msg_id, item["hash"], entry["hashes"], entry["kinds"],
                    msg_id not in stored, recorded, second_source,
                    None if item["at_ms"] is None else _seconds(item["at_ms"]))
                row = stored.get(msg_id)
                if row is not None:
                    if row["session_id"] != session:
                        raise CaptureRefused(
                            ifc.REQUEST_ID_REUSED, "capture",
                            f"{msg_id} is stored for another session "
                            f"({row['session_id']}); an id belongs to one session")
                    moved_from = row["attribution"]
                    final = _move(moved_from, who)
                    if final != moved_from:
                        conn.execute(
                            "UPDATE owner_messages SET attribution=? "
                            "WHERE message_id=?", (final, msg_id))
                        moved.append({"message_id": msg_id, "from": moved_from,
                                      "to": final, "reason": reason})
                        seq = _write_event(
                            conn, known_events, seq,
                            {"type": "attribution", "time": item["at_ms"]},
                            "message", msg_id,
                            "attribution:%s->%s:%s" % (moved_from, final,
                                                       reason or "second-source"))
                        row["attribution"] = final
                    if item["at_ms"] is not None and row["at"] != _iso(
                            item["at_ms"], stamp):
                        conn.execute(
                            "UPDATE owner_messages SET at=? WHERE message_id=?",
                            (_iso(item["at_ms"], stamp), msg_id))
                    skipped.append(msg_id)
                    continue
                conn.execute(
                    "INSERT INTO owner_messages(message_id, session_id, at, "
                    "turn_position, text_hash, prompt_id, attribution, lane, "
                    "source, unread_reason) VALUES(?, ?, ?, ?, ?, ?, ?, NULL, ?, "
                    "NULL)",
                    (msg_id, session, _iso(item["at_ms"], stamp), item["turn"],
                     item["hash"], prompt_id, who, SOURCE))
                stored[msg_id] = {"message_id": msg_id, "session_id": session,
                                  "at": _iso(item["at_ms"], stamp),
                                  "turn_position": item["turn"],
                                  "text_hash": item["hash"],
                                  "prompt_id": prompt_id,
                                  "attribution": who}
                added.append(msg_id)
            turns = _write_turns(conn, session, records, stamp)
            _write_events(conn, records, stamp, known_events, seq)
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("capture", exc) from None
    attribution = {"governor": 0, "owner": 0, "unattributed": 0}
    for row in conn.execute(
            "SELECT attribution, COUNT(*) FROM owner_messages WHERE session_id=? "
            "GROUP BY attribution", (session,)):
        attribution[row[0]] = row[1]
    return {"session": session, "added": added, "skipped": skipped,
            "moved": moved, "messages": len(order), "turns": turns,
            "without_id": anonymous, "host_activation": activations,
            "problems": problems,
            "events": conn.execute("SELECT COUNT(*) FROM host_events"
                                   ).fetchone()[0],
            "governor": attribution.get("governor", 0),
            "owner": attribution.get("owner", 0),
            "unattributed": attribution.get("unattributed", 0)}


def _move(stored, computed):
    """A repeat may move a row only these two ways; never towards governor.

    A differing hash needs no clause of its own: a second text on an id makes the
    log carry two texts, so `computed` is already `unattributed`.
    """
    if computed == stored:
        return stored
    if stored == "unattributed" and computed == "owner":
        return "owner"
    if stored == "governor" and computed == "unattributed":
        return "unattributed"
    return stored


def mark_unread(conn, session_id, message_ids, reason):
    """Record why an evidence pass did not read these messages."""
    session = _text(session_id, "mark_unread", "session_id")
    ids = [_text(one, "mark_unread", "a message id")
           for one in message_ids or ()]
    if not ids:
        raise CaptureRefused(ifc.ARGUMENT_MISSING, "mark_unread",
                             "no message id to mark")
    why = _text(reason, "mark_unread", "reason")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            missing = [one for one in ids if conn.execute(
                "SELECT 1 FROM owner_messages WHERE message_id=? AND session_id=?",
                (one, session)).fetchone() is None]
            if missing:
                raise CaptureRefused(
                    ifc.REQUEST_NOT_BOUND, "mark_unread",
                    f"{sorted(missing)} are not messages of this session")
            for one in ids:
                conn.execute("UPDATE owner_messages SET unread_reason=? "
                             "WHERE message_id=? AND session_id=?",
                             (why, one, session))
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("mark_unread", exc) from None
    return {"marked": ids, "reason": why}
