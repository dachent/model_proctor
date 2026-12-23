#!/usr/bin/env python3
"""owner_count — the independent count, the custody copy and the evidence pass.

**Why a second reader.** A count taken by the capture's own parser cannot show a
mistake in it. So this module imports nothing from `owner_input`; it walks the
host log itself and asks one question of every record: does it carry, at any
depth up to the message, a user role (case-folded), a `promptId`, a `promptIds`
entry or a `messageId`? If it does, it must be one of the shapes this module
knows — a `turn.prompt`, a `prompt.steered` or a `context.append_message`, and in
the latter two the message object must carry a role — or it is `unknown_shape`,
named with its position and type and making the comparison a mismatch. The types
that legitimately carry such a field and are no message are listed in
`NOT_MESSAGE_TYPES`, read from the replay corpus and the projection adapter, and
`test_owner_count.py` proves the corpus adds none.

The count is by id, never by total: every entry of `promptIds` counts, an id in
the log and not in the store, an id in the store and not in the log, an id the
log carries with two contents, and an entry with no id are each reported. The
hash is the identity of the whole content (text parts joined, non-text parts
canonicalised), with `surrogatepass`, over lines split on "\\n" only.

**Custody (R9).** The host log and `trace.db` are both agent-written, so at
session end the governor copies the log into custody, hashes the bytes, records
`host_log_copies`, and the count runs on **that copy**. A copy is written to a
temporary name and renamed to `<log>.<sha256>`; the newest previous copy must be
a prefix of the new bytes, else `log_rewritten` names both and both stay. A copy
with a half last line is kept and the count names it; the next close then goes on
normally. Five ways of losing the log each have a name and none is "0 messages".

**The pass (R8).** `evidence_pass` takes no log from its caller: for each session
it reads the newest `host_log_copies` row, hashes that file again, and compares
the store with that copy **now**. A message captured after the count makes it
stale: incomplete, by name. Coverage is then built per session with that
session's prompts only and checked by `owner_coverage` (reused, not rebuilt); a
session with no copy or no user message, an imported session left out, a lane
input naming a session the pass does not cover, and a lane input claiming an id
the log does not hold are all named and make the pass incomplete. The last count
row is reported, never used for the verdict.

PARTIAL: the caller is the governor at session end and the evidence pass (S7a,
S11-inc). Python 3.10, standard library only.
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
import owner_coverage
import state_schema
import sweeper

INTERFACE = "OwnerCount"
ORACLE = "custody_copy"
STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%f"
#: The host's own origins: not a person's message.
HOST_ORIGINS = ("injection", "task", "cron_job", "skill_activation",
                "system_trigger")
ACTIVATION = "skill_activation"
MESSAGE_TYPES = ("turn.prompt", "prompt.steered", "context.append_message")
PROMPT_TYPES = ("turn.prompt", "prompt.steered")
APPEND_TYPE = "context.append_message"
#: Record types that legitimately carry a role or a message/prompt id and are no
#: message. Read from `harnesses/kimi-code/replay/behaviour/*.json` (tool_call,
#: tool_result, agent_text, turn_ended, turn_cancel, prompt_aborted,
#: interruption_recorded, prompt_removed, hook_summary, owner_queued) and from
#: `replay/kimi_wire_projection.py` (the wire types it does not project).
NOT_MESSAGE_TYPES = (
    "context.append_loop_event", "prompt.aborted", "prompt.removed",
    "prompt.queued", "prompt.submitted_failed", "turn.begin", "turn.cancel",
    "turn.ended", "step.begin", "step.end", "interruptionReminder.recorded",
    "hook.summary", "hook.finished", "metadata", "usage.record",
    "file_history.snapshot", "file_history.restore", "tool.discovered",
    "session.updated",
)
MAX_TIME_MS = 4102444800000
#: Codes this module names itself; `interfaces.CODES` is used where one fits.
REFUSALS = ("log_missing", "log_empty", "log_unreadable", "log_truncated",
            "log_locked", "log_refused", "log_changed_during_copy",
            "log_rewritten", "custody_copy_exists", "custody_unwritable",
            "copy_changed", "record_invalid")


class CountRefused(RuntimeError):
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
    """One record the counter cannot read; named in the result, never fatal."""

    def __init__(self, reason, detail=None):
        self.reason = reason
        self.detail = detail
        super().__init__(reason + (f": {detail}" if detail else ""))


def _store_refusal(call, error):
    if isinstance(error, sqlite3.ProgrammingError):
        return CountRefused(ifc.ARGUMENT_MISSING, call,
                            "the connection is closed or cannot be used")
    text = str(error).lower()
    if "locked" in text or "busy" in text:
        return CountRefused(ifc.LOCK_HELD, call, str(error))
    if "no such table" in text or "no such column" in text:
        return CountRefused(ifc.SCHEMA_REFUSED, call, str(error))
    if isinstance(error, sqlite3.IntegrityError):
        return CountRefused(ifc.REQUEST_ID_REUSED, call, str(error))
    return CountRefused(ifc.SCHEMA_REFUSED, call, str(error))


def _text(value, call, name):
    if not isinstance(value, str) or not value.strip():
        raise CountRefused(ifc.ARGUMENT_MISSING, call, f"no {name}")
    return value


def _stamp(at=None):
    return at or datetime.now(timezone.utc).strftime(STAMP_FORMAT)


def message_hash(text, extra):
    material = text if not extra else text + "\x01" + extra
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def content_of(content, call="read_log", position=None):
    """`(text, extra)`: the same canonical form the capture writes."""
    if isinstance(content, str):
        return content, ""
    if content is None:
        return "", ""
    if not isinstance(content, list):
        raise _Bad("malformed-content", "content that is not a string or a list")
    text, extra = [], []
    for part in content:
        if not isinstance(part, dict):
            raise _Bad("malformed-content", "a content part that is not an object")
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            text.append(part["text"])
        else:
            extra.append(json.dumps(part, sort_keys=True, ensure_ascii=False))
    return "".join(text), "\x00".join(extra)


def _origin(record, position):
    origin = record.get("origin")
    if origin is None:
        return None
    if not isinstance(origin, dict):
        raise _Bad("malformed-origin", "an origin that is not an object")
    return origin.get("kind")


def _id(value, field, position):
    if not isinstance(value, str) or not value.strip():
        raise _Bad("malformed-id", f"{field} is not a non-empty string")
    return value


def _time_ms(value, position):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Bad("malformed-time", "a time that is not a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise _Bad("malformed-time", "a time that is not finite")
    if value < 0 or value > MAX_TIME_MS:
        raise _Bad("malformed-time", "a time outside 1970..2100")
    return value


def _reparse_component(path):
    for item in [path] + list(path.parents):
        if sweeper.is_reparse_point(item):
            return item
    return None


def _checked_path(path, call="read_log"):
    path = Path(path)
    if not os.path.exists(sweeper.extended_path(path)):
        raise CountRefused("log_missing", call, str(path))
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        raise CountRefused("log_refused", call,
                           f"{component} is a reparse point and is not followed")
    return path


def _read_bytes(path, call="read_log"):
    try:
        with open(sweeper.extended_path(path), "rb") as stream:
            return stream.read()
    except PermissionError:
        raise CountRefused("log_locked", call, str(path)) from None
    except OSError as exc:
        raise CountRefused("log_unreadable", call,
                           f"{path}: {type(exc).__name__}") from None


def _records_of(raw, path, call="read_log"):
    """`[(position, record, line_hash)]`, split on "\\n" only."""
    try:
        body = raw.decode("utf-8")
    except UnicodeError as exc:
        raise CountRefused("log_unreadable", call,
                           f"{path}: {type(exc).__name__}") from None
    if body.startswith("\ufeff"):
        body = body[1:]
    lines = body.split("\n")
    newline_ended = raw.endswith(b"\n")
    records = []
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
                raise CountRefused("log_truncated", call,
                                   f"{path}[{index + 1}]: a half last line") \
                    from None
            raise CountRefused("log_unreadable", call,
                               f"{path}[{index + 1}]: not JSON") from None
        if not isinstance(record, dict):
            raise CountRefused("log_unreadable", call,
                               f"{path}[{index + 1}]: a line that is not an "
                               f"object") from None
        digest = hashlib.sha256(line.encode("utf-8", "surrogatepass")).hexdigest()
        records.append((index + 1, record, digest))
    if not records:
        raise CountRefused("log_empty", call, str(path))
    return records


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


def _ids_of(record, position):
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
            raise CountRefused("record_invalid", "read_log",
                               f"an append_message with no message object at "
                               f"record {position}")
        if message.get("id") is not None:
            ids.append(_id(message.get("id"), "message.id", position))
    return ids


def _task_ids(records):
    out = set()
    for position, record, _ in records:
        if record.get("type") not in (PROMPT_TYPES + (APPEND_TYPE,)):
            continue
        try:
            if _origin(record, position) != "task":
                continue
            out.update(_ids_of(record, position))
        except (_Bad, CountRefused):
            continue
    return out


def _classify(position, record, task_ids):
    """`(kind, ids, text, extra, at_ms)`, `("unknown", type)` or None."""
    kind = record.get("type")
    if kind in NOT_MESSAGE_TYPES:
        return None
    if kind == "turn.prompt":
        origin = _origin(record, position)
        if origin in HOST_ORIGINS:
            return None
        text, extra = content_of(record.get("input"), position=position)
        return (kind, _ids_of(record, position), text, extra,
                _time_ms(record.get("time"), position))
    if kind == "prompt.steered":
        ids = _ids_of(record, position)
        if any(isinstance(one, str) and one.startswith("task:")
               and one in task_ids for one in ids):
            return None
        text, extra = content_of(record.get("content"), position=position)
        return (kind, ids, text, extra, _time_ms(record.get("time"), position))
    if kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            raise CountRefused("record_invalid", "read_log",
                               f"an append_message with no message object at "
                               f"record {position}")
        role = message.get("role")
        if not isinstance(role, str) or not role.strip():
            raise _Bad("missing-role", "an append_message whose message has no role")
        if role.casefold() != "user":
            return None
        if _origin(message, position) in HOST_ORIGINS:
            return None
        text, extra = content_of(message.get("content"), position=position)
        return (kind, _ids_of(record, position), text, extra,
                _time_ms(record.get("time"), position))
    if _carries_message_field(record):
        raise _Bad("unknown-shape", "a record this counter does not know")
    return None


def read_log(path):
    """The raw user-role count of one log, and every record it cannot read.

    A problem of one record is named in `problems` (position, type, reason, the
    hash of its line — never its text) and the walk goes on; the comparison is
    then a mismatch. The file itself is the only thing that refuses.
    """
    path = _checked_path(path)
    raw = _read_bytes(path)
    if not raw:
        raise CountRefused("log_empty", "read_log", str(path))
    records = _records_of(raw, path)
    task_ids = _task_ids(records)
    ids = {}
    without_id = []
    problems = []
    user_records = 0
    activations = 0
    for position, record, line_hash in records:
        try:
            shape = _classify(position, record, task_ids)
        except _Bad as exc:
            problems.append({"position": position,
                             "type": str(record.get("type")),
                             "reason": exc.reason, "line_hash": line_hash})
            continue
        if shape is None:
            if record.get("type") == "turn.prompt" and _is_activation(record):
                activations += 1
            continue
        kind, message_ids, text, extra, at_ms = shape
        digest = message_hash(text, extra)
        user_records += 1
        if not message_ids:
            without_id.append({"position": position, "at": at_ms,
                               "text_hash": digest})
            continue
        for msg_id in message_ids:
            ids.setdefault(msg_id, set()).add(digest)
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw), "records": len(records),
            "user_records": user_records, "count": len(ids),
            "ids": {key: sorted(value) for key, value in ids.items()},
            "doubles": sorted(key for key, value in ids.items()
                              if len(value) > 1),
            "without_id": without_id, "problems": problems,
            "host_activation": activations}


def _is_activation(record):
    origin = record.get("origin")
    return isinstance(origin, dict) and origin.get("kind") == ACTIVATION


def compare(log, stored_ids):
    """The log's ids against the store's, by id; never by total."""
    stored = {str(one) for one in stored_ids}
    logged = set(log["ids"])
    missing_in_store = sorted(logged - stored)
    missing_in_log = sorted(stored - logged)
    double = list(log["doubles"])
    problems = list(log["problems"])
    without_id = list(log["without_id"])
    return {"missing_in_store": missing_in_store,
            "missing_in_log": missing_in_log, "double": double,
            "without_id": without_id, "problems": problems,
            "records": log["user_records"], "distinct": log["count"],
            "log_count": log["count"], "store_count": len(stored),
            "match": not (missing_in_store or missing_in_log or double
                          or problems or without_id)}


def _parse_at(value):
    try:
        parsed = datetime.strptime(str(value), STAMP_FORMAT)
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc).strftime(STAMP_FORMAT)


def _destination(custody_dir, session, source, digest):
    return Path(custody_dir) / session / ("%s.%s" % (source.name, digest))


def _write_copy(destination, raw, source):
    """A temporary name in the same folder, then the digest name; never a clobber."""
    target = sweeper.extended_path(destination)
    folder = sweeper.extended_path(destination.parent)
    try:
        os.makedirs(folder, exist_ok=True)
        temporary = os.path.join(folder, ".tmp-%s" % uuid.uuid4().hex)
        try:
            with open(temporary, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError as exc:
        raise CountRefused("custody_unwritable", "copy_to_custody",
                           f"{destination}: {type(exc).__name__}") from None


def copy_to_custody(control_conn, sid, log_path, custody_dir, *, at=None,
                    reader=None):
    """Copy the log into custody under its digest; record the copy.

    The newest previous copy of this session must be a prefix of the new bytes:
    an agent-written log grows, and a log that changed inside is `log_rewritten`
    with both copies kept.
    """
    session = _text(sid, "copy_to_custody", "session id")
    source = _checked_path(log_path, "copy_to_custody")
    try:
        known = control_conn.execute("SELECT 1 FROM sessions WHERE sid=?",
                                     (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal("copy_to_custody", exc) from None
    if known is None:
        raise CountRefused(
            ifc.REQUEST_NOT_BOUND, "copy_to_custody",
            f"session {session} is not in the register; a copy of its log has "
            f"no session to hang from (S2-P01 imports it)")
    try:
        before = os.stat(sweeper.extended_path(source))
    except PermissionError:
        raise CountRefused("log_locked", "copy_to_custody", str(source)) from None
    except OSError as exc:
        raise CountRefused("log_unreadable", "copy_to_custody",
                           f"{source}: {type(exc).__name__}") from None
    if before.st_size == 0:
        raise CountRefused("log_empty", "copy_to_custody", str(source))
    read = reader or (lambda path: _read_bytes(path, "copy_to_custody"))
    try:
        raw = read(source)
    except FileNotFoundError:
        raise CountRefused("log_missing", "copy_to_custody", str(source)) from None
    except OSError as exc:
        raise CountRefused("log_unreadable", "copy_to_custody",
                           f"{source}: {type(exc).__name__}") from None
    after = os.stat(sweeper.extended_path(source))
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns) \
            or len(raw) != before.st_size:
        raise CountRefused(
            "log_changed_during_copy", "copy_to_custody",
            f"{source}: {before.st_size} bytes before, {len(raw)} read, "
            f"{after.st_size} after")
    if not raw:
        raise CountRefused("log_empty", "copy_to_custody", str(source))
    digest = hashlib.sha256(raw).hexdigest()

    try:
        previous = control_conn.execute(
            "SELECT id, path, sha256, bytes FROM host_log_copies WHERE sid=? "
            "ORDER BY copied_at DESC, id DESC LIMIT 1", (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal("copy_to_custody", exc) from None
    previous_bytes = b""
    if previous is not None:
        try:
            previous_bytes = _read_bytes(Path(previous["path"]),
                                         "copy_to_custody")
        except CountRefused:
            previous_bytes = b""

    destination = _destination(custody_dir, session, source, digest)
    reused = False
    if os.path.exists(sweeper.extended_path(destination)):
        try:
            with open(sweeper.extended_path(destination), "rb") as stream:
                existing = stream.read()
        except OSError as exc:
            raise CountRefused("custody_unwritable", "copy_to_custody",
                               f"{destination}: {type(exc).__name__}") from None
        if hashlib.sha256(existing).hexdigest() != digest:
            raise CountRefused(
                "custody_copy_exists", "copy_to_custody",
                f"{destination} holds other bytes; custody is append-only")
        reused = True
    else:
        _write_copy(destination, raw, source)

    if previous_bytes and not raw.startswith(previous_bytes):
        raise CountRefused(
            "log_rewritten", "copy_to_custody",
            f"the last copy {previous['path']} is not a prefix of the new "
            f"bytes; both are kept and the rewrite is named")

    info = None
    role_counts = None
    try:
        info = read_log(destination)
        role_counts = json.dumps({"records": info["records"],
                                  "user_records": info["user_records"],
                                  "distinct_ids": info["count"]}, sort_keys=True)
    except CountRefused as exc:
        role_counts = json.dumps({"refused": exc.code}, sort_keys=True)
    row_id = "copy:%s:%s" % (session, digest)
    stamp = _stamp(at)
    try:
        control_conn.execute("BEGIN IMMEDIATE")
        try:
            row = control_conn.execute(
                "SELECT path, sha256, bytes FROM host_log_copies WHERE id=?",
                (row_id,)).fetchone()
            if row is None:
                control_conn.execute(
                    "INSERT INTO host_log_copies(id, sid, path, sha256, bytes, "
                    "copied_at, role_counts) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (row_id, session, str(destination), digest, len(raw), stamp,
                     role_counts))
            elif not (row["path"] == str(destination)
                      and row["sha256"] == digest and row["bytes"] == len(raw)):
                raise CountRefused(
                    ifc.REQUEST_ID_REUSED, "copy_to_custody",
                    f"{row_id} is recorded with other data")
            else:
                reused = True
            control_conn.execute("COMMIT")
        except BaseException:
            try:
                control_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("copy_to_custody", exc) from None
    return {"id": row_id, "path": str(destination), "sha256": digest,
            "bytes": len(raw), "reused": reused, "count": info}


def close_session(control_conn, trace_conn, sid, log_path, custody_dir, *,
                  at=None, reader=None):
    """The session-end moment: copy, count on the copy, record the comparison.

    The `session_counts` row means, for S7a: `owner_messages` is the rows of the
    session attributed to the owner, `governor_prompts` the rows attributed to
    the governor, `unattributed` the rest — and **their sum is the store's count,
    the number the oracle is compared with**. `mismatch` is 1 when that by-id
    comparison fails, and 0 only when it holds.
    """
    session = _text(sid, "close_session", "session id")
    copy = copy_to_custody(control_conn, session, log_path, custody_dir,
                           at=at, reader=reader)
    info = copy["count"] if copy["count"] is not None else read_log(copy["path"])
    try:
        stored = {row["message_id"] for row in trace_conn.execute(
            "SELECT message_id FROM owner_messages WHERE session_id=?",
            (session,))}
        attribution = {"governor": 0, "owner": 0, "unattributed": 0}
        for row in trace_conn.execute(
                "SELECT attribution, COUNT(*) FROM owner_messages "
                "WHERE session_id=? GROUP BY attribution", (session,)):
            attribution[row[0]] = row[1]
    except sqlite3.Error as exc:
        raise _store_refusal("close_session", exc) from None
    comparison = compare(info, stored)
    stamp = _stamp(at)
    try:
        control_conn.execute("BEGIN IMMEDIATE")
        try:
            control_conn.execute(
                "INSERT INTO session_counts(sid, at, owner_messages, "
                "governor_prompts, unattributed, mismatch, oracle_source) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (session, stamp, attribution.get("owner", 0),
                 attribution.get("governor", 0),
                 attribution.get("unattributed", 0),
                 0 if comparison["match"] else 1, ORACLE))
            control_conn.execute("COMMIT")
        except BaseException:
            try:
                control_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("close_session", exc) from None
    return {"copy": {key: copy[key] for key in
                     ("id", "path", "sha256", "bytes", "reused")},
            "count": info, "comparison": comparison,
            "session_counts": {"sid": session, "at": stamp,
                               "owner_messages": attribution.get("owner", 0),
                               "governor_prompts": attribution.get("governor", 0),
                               "unattributed": attribution.get("unattributed", 0),
                               "mismatch": 0 if comparison["match"] else 1,
                               "oracle_source": ORACLE}}


def _open_trace(handle):
    if isinstance(handle, sqlite3.Connection):
        return handle, False
    if not isinstance(handle, (str, os.PathLike)):
        raise CountRefused(ifc.ARGUMENT_MISSING, "evidence_pass",
                           "a session needs its trace store")
    return state_schema.open_trace(Path(handle)), True


def _newest_copy(control_conn, session):
    try:
        row = control_conn.execute(
            "SELECT * FROM host_log_copies WHERE sid=? "
            "ORDER BY copied_at DESC, id DESC LIMIT 1", (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    return dict(row) if row is not None else None


def _latest_count(control_conn, session):
    try:
        row = control_conn.execute(
            "SELECT * FROM session_counts WHERE sid=? "
            "ORDER BY at DESC LIMIT 1", (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    return dict(row) if row is not None else None


def _coverage_record(control_conn, session, conn, covered, unread):
    """One `owner_coverage` entry, with **this** session's prompts only."""
    stored = [row["message_id"] for row in conn.execute(
        "SELECT message_id FROM owner_messages WHERE session_id=? "
        "ORDER BY at, message_id", (session,))]
    stored_unread = {row["message_id"]: row["unread_reason"] for row in
                     conn.execute("SELECT message_id, unread_reason FROM "
                                  "owner_messages WHERE session_id=? AND "
                                  "unread_reason IS NOT NULL", (session,))}
    for key, value in unread.items():
        stored_unread.setdefault(key, value)
    governor = [{"id": row["prompt_id"], "text_sha256": row["text_hash"],
                 "session": session, "at": row["at"]}
                for row in conn.execute(
                    "SELECT prompt_id, text_hash, at FROM governor_prompts "
                    "WHERE session_id=?", (session,))]
    entry = {"session": session, "captured_ids": stored,
             "covered_ids": sorted(covered),
             "unread": [{"id": key, "reason": value}
                        for key, value in sorted(stored_unread.items())]}
    return entry, governor


def evidence_pass(control_conn, sessions, lane_inputs=(), **unexpected):
    """The pass over every session: the custody copy now, and its coverage.

    A `log` named by the caller — as a keyword or in a session entry — is
    ignored and reported as ignored: the log is always the newest custody copy.
    """
    ignored = []
    reasons: list = []
    for key in sorted(unexpected):
        if key == "log":
            ignored.append("log")
            continue
        raise CountRefused(
            ifc.REQUEST_INVALID, "evidence_pass",
            f"{key} is not accepted by the evidence pass")
    covered = {}
    lane_sessions = set()
    for item in lane_inputs or ():
        if not isinstance(item, dict):
            raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                               "a lane input is an object")
        session = _text(item.get("session"), "evidence_pass",
                        "a lane input session")
        ids = item.get("ids")
        if not isinstance(ids, (list, tuple, set)):
            raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                               "a lane input names its ids as a list")
        lane_sessions.add(session)
        covered.setdefault(session, set()).update(str(one) for one in ids)

    specs, entries, counts, governor = [], [], {}, []
    seen, asked = set(), set()
    for item in sessions or ():
        if not isinstance(item, dict):
            raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                               "a session is an object")
        session = _text(item.get("session"), "evidence_pass", "a session id")
        if session in seen:
            raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                               f"session {session} is listed twice")
        seen.add(session)
        asked.add(session)
        if "log" in item:
            ignored.append("log")
        unread = {}
        for extra in item.get("unread") or ():
            if not isinstance(extra, dict) or not extra.get("id"):
                raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                                   "an unread entry needs an id and a reason")
            reason = str(extra.get("reason") or "").strip()
            if not reason:
                reasons.append("session %s: unread entry %s carries no reason and "
                               "accounts for nothing" % (session, extra["id"]))
                continue
            unread[str(extra["id"])] = reason
        conn, own = _open_trace(item.get("trace"))
        try:
            entry, prompts = _coverage_record(control_conn, session, conn,
                                              covered.get(session, set()), unread)
            stored = {row["message_id"] for row in conn.execute(
                "SELECT message_id FROM owner_messages")}
        except sqlite3.Error as exc:
            raise _store_refusal("evidence_pass", exc) from None
        finally:
            if own:
                conn.close()
        governor.extend(prompts)
        entries.append(entry)
        counts[session] = _latest_count(control_conn, session)

        copy = _newest_copy(control_conn, session)
        if copy is None:
            reasons.append("session %s has no custody copy: not measured, not "
                           "zero" % session)
            continue
        try:
            info = read_log(copy["path"])
        except CountRefused as exc:
            reasons.append("session %s: the custody copy cannot be counted (%s)"
                           % (session, exc.code))
            continue
        if info["sha256"] != copy["sha256"]:
            raise CountRefused(
                "copy_changed", "evidence_pass",
                f"session {session}: {copy['path']} does not hash to the copy "
                f"recorded at {copy['copied_at']}")
        comparison = compare(info, stored)
        specs.append({"log": copy["path"], "session": session})
        counts[session] = dict(counts[session] or {},
                               custody_copy=copy["id"],
                               compared_at=info["sha256"])
        if not comparison["match"]:
            reasons.append(
                "session %s: the store and the custody copy differ now "
                "(in the store and not the copy=%s, in the copy and not the "
                "store=%s, double=%s, bad records=%s, without an id=%d)"
                % (session, comparison["missing_in_log"],
                   comparison["missing_in_store"], comparison["double"],
                   [item["position"] for item in comparison["problems"]],
                   len(comparison["without_id"])))

    if not specs:
        reasons.append("no session has a custody copy to pass over")
    record = {"schema_version": 1, "sessions": entries,
              "governor_prompts": governor}
    result = owner_coverage.check_all(specs, record) if specs else {
        "complete": False, "sessions": [], "unmatched_sessions": []}
    for report in result["sessions"]:
        if not report.coverage_complete:
            reasons.append(
                "session %s: %d uncovered, %d not captured, %d undumped window(s)"
                % (report.session, len(report.uncovered),
                   len(report.not_captured), len(report.windows)))
        if report.unknown_coverage:
            reasons.append("session %s: a lane input claims %s, which the log "
                           "does not hold" % (report.session,
                                              report.unknown_coverage))
    for session in sorted(lane_sessions - asked):
        reasons.append("a lane input names session %s, which the pass does not "
                       "cover" % session)
    try:
        imported = {row["sid"] for row in control_conn.execute(
            "SELECT sid FROM sessions")}
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    for session in sorted(imported - asked):
        reasons.append("session %s is imported and the pass left it out"
                       % session)
    complete = (not reasons
                and not result["unmatched_sessions"]
                and all(report.coverage_complete
                        for report in result["sessions"]))
    return {"complete": complete,
            "sessions": [report.as_dict() for report in result["sessions"]],
            "unmatched_sessions": result["unmatched_sessions"],
            "counts": counts, "reasons": reasons,
            "ignored": sorted(set(ignored))}
