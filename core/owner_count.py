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
that legitimately carry such a field and are no message are exactly the fields
F5 names (`EXEMPT_FIELDS`): a promptId on `prompt.completed`, a messageId on
`context.append_loop_event`, and nothing else in the same record.

**One record never stops the count.** The work on one record — its shape, its
ids, its place among the notices — runs inside one guard: an exception becomes a
problem of that record (position, type as text, reason, the hash of its line;
never its text) and the walk goes on. An id the store cannot hold (a lone
surrogate) and an integer outside SQLite's 64-bit range are named, never stored.
Only the **file** refuses (missing, locked, not UTF-8, a middle line that is no
JSON, a half last line, empty).

The count is by id, never by total: every entry of `promptIds` counts, an id in
the log and not in the store, an id in the store and not in the log, an id the
log carries with two contents, and an entry with no id are each reported. The
hash is the identity of the whole content (text parts joined, non-text parts
canonicalised), with `surrogatepass`, over lines split on "\\n" only.

**THE INVARIANT (the pass).** A session is COMPLETE only if every message in
**every file** of its custody folder is in the store and read. The pass reads
every file (with or without a row) through this module's own reader; the file's
name must be its hash; a half last line counts up to its last full line. A
message in a file and not in the store is named with the file to capture; a
message without an id, and a bad record, that the closed copy does not hold too,
is named; a stored id the closed copy does not hold is excused when any file
holds it with that hash, by name, and it still needs its coverage or an unread
reason. A row whose file is missing or changed is named. The same id with two
texts across files is named and a person must decide.

**Custody (R9).** The host log and `trace.db` are both agent-written, so at
session end the governor copies the log into custody, hashes the bytes, records
`host_log_copies`, and the count runs on **that copy**. A copy is written to a
temporary name and renamed to `<log>.<sha256>`. A session has one custody
folder: it is recorded in `control.db` before the first file is written into it,
a close into another folder refuses by name, and the pass scans the recorded
folder and every folder a row names. Every close that ends without a
refusal records **the copy it closed** as a `note` event; THE CLOSED COPY is the
last such record by event **seq**, and `copied_at` decides nothing. The prefix
rule compares the new bytes with the closed copy (by the row's byte count, or up
to the last full line when that copy's last line was half; at the first close
also with the existing copy rows), else `log_rewritten` records the rewrite and
both copies stay. Five ways of losing the log each have a name and none is "0
messages".

**The way back (S3).** `settle_rewrite(control_conn, sid, actor, reason)` is the
only thing that clears a `log_rewritten`. It reads the old closed copy and the
copy settled on through the one reader and stores and returns the ids only the
old copy holds, or holds with another hash (`lost`) — information, not a judge.
One `note` event (through the one `Ledger`) carries both hashes, both paths, the
actor, the reason and `lost`. Both copies stay, and from then on the log that
stands now is the base of the prefix rule; the pass is INCOMPLETE while a rewrite
is unsettled and while a settlement has not been closed. Order is event seq,
never a stamped time; the event id carries the revision, so settling B, then C,
then B again are three events. The actor is the name that was given; the caller
must check who it is.

**A notice that arrives late (S2).** A `task:` steer may be stored as a message
at the close and its notice (same id, same hash) may arrive after a resume. The
row stays; the capture writes an event saying so; this counter removes the id
from the log's messages and `compare` leaves the stored row out **by name**
(`late_notices`), so an honest log is COMPLETE again. Other text is never
excused. The counter also keeps every id of a steer whose notice is still
pending: one waiting id never hides its siblings.

**The pass (R8).** `evidence_pass` takes no log from its caller: for each session
it reads every file of the custody folder and compares the store with the closed
copy **now**. A message captured after the count makes it stale: incomplete, by
name. A record the reader could not place, a late notice the log does not hold, a
lost id the store does not hold, and an excused id without coverage or an unread
reason are all named and make the pass incomplete. Coverage is then built per
session with that session's prompts only — the governor's own record in
`control.db`'s prompt events, never the agent's `trace.db`; a session the record
knows no prompt for is read from its own store, and the note says so — and
checked by `owner_coverage` (reused,
not rebuilt); a session with no copy or no user message, an imported session left
out, a lane input naming a session the pass does not cover, and a lane input
claiming an id the log does not hold are all named and make the pass incomplete.
The last count row is reported, never used for the verdict; `notes` carry what a
person needs to see, such as a settlement.

PARTIAL: the caller is the governor at session end and the evidence pass (S7a,
S11-inc). Python 3.10, standard library only.
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import interfaces as ifc
import half_line
import host_log
import ledger
import owner_coverage
import state_schema
import sweeper

INTERFACE = "OwnerCount"
ORACLE = "custody_copy"
STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%f"
#: A prompt's text hash has the form of one: a lowercase SHA-256 hexdigest (R24).
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
#: The host's own origins: not a person's message.
HOST_ORIGINS = ("injection", "task", "cron_job", "skill_activation",
                "system_trigger")
ACTIVATION = "skill_activation"
MESSAGE_TYPES = ("turn.prompt", "prompt.steered", "context.append_message",
                 "turn.steer")
PROMPT_TYPES = ("turn.prompt", "prompt.steered")
APPEND_TYPE = "context.append_message"
#: A type is exempt only for the exact field named in the facts (F5): a companion
#: record may carry this field and still be no message. Anything else that looks
#: like a user message is unknown_shape.
EXEMPT_FIELDS = {
    "prompt.completed": (((None,), "promptId"),),
    "context.append_loop_event": ((("event",), "messageId"),),
}
MAX_TIME_MS = 4102444800000
#: Codes this module names itself; `interfaces.CODES` is used where one fits.
REFUSALS = ("log_missing", "log_empty", "log_unreadable", "log_truncated",
            "log_locked", "log_refused", "log_changed_during_copy",
            "log_rewritten", "custody_copy_exists", "custody_unwritable",
            "custody_folder_changed", "copy_changed",
            # STO-4: the staged copy of a close (its folder, the bytes read
            # back, and the refusal to place anything that was not screened)
            "staging_unusable", "staging_unreadable", "staging_changed",
            "scan_required", "staging_held")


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
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _Bad("id-not-storable", f"{field} cannot be stored") from None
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


def _records_of(raw, path, call="read_log", half_ok=False):
    """`([(position, record, line_hash)], half)`, split on "\\n" only.

    `half_ok` reads a file whose last line was cut up to its last full line, by
    the one bytes rule (`half_line.split`); a cut inside a multi-byte character
    is an ordinary half line. `half` is the hash of what was left, or "".
    """
    usable, dropped = half_line.split(raw, half_ok)
    half = hashlib.sha256(dropped).hexdigest() if dropped else ""
    if not usable.strip() and raw.strip():
        return [], half               # a file whose only line is half
    try:
        body = usable.decode("utf-8")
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
        except RecursionError:
            records.append((index + 1, None,
                            hashlib.sha256(line.encode("utf-8",
                                                       "surrogatepass")
                                           ).hexdigest()))
            continue
        except ValueError:
            if index == last and not newline_ended:
                if half_ok:
                    break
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
    return records, half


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
    """Every message-ish field of the record, as `(scope path, field)`.

    The scopes are the record, `message`, `event` and `event.message`; nothing
    below `event.args`, `event.display` or a tool result is looked at (F5).
    """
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
        if message is None:
            return []             # a bare record: named as a problem, no id
        if not isinstance(message, dict):
            raise _Bad("no-message-object",
                       "an append_message whose message is not an object")
        if message.get("id") is not None:
            ids.append(_id(message.get("id"), "message.id", position))
    return ids


def _notice_keys(records, named=None):
    """`{(id, hash)}` of the host's own notice records (F2); one bad record is named."""
    out = set()
    for position, record, line_hash in records:
        if record is None:
            continue
        kind = record.get("type")
        if kind not in (PROMPT_TYPES + (APPEND_TYPE,)):
            continue
        try:
            message = record.get("message")
            scope = record if kind == "turn.prompt" else message
            if not isinstance(scope, dict):
                continue          # the main walk names this record
            origin = _origin(scope, position)
            if origin != "task":
                continue
            ids = _ids_of(record, position)
            text, extra = _body(record, kind, position)
        except _Bad as exc:
            if named is not None:
                named(position, record, exc.reason, line_hash)
            continue
        except Exception as exc:
            if named is not None:
                named(position, record, _reason_of(exc), line_hash)
            continue
        digest = message_hash(text, extra)
        for one in ids:
            out.add((one, digest))
    return out


def _reason_of(exc):
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str) and reason:
        return reason
    return "unreadable-" + type(exc).__name__.lower()


def _body(record, kind, position):
    if kind in ("turn.prompt", "turn.steer"):
        return content_of(record.get("input"), position=position)
    if kind == "prompt.steered":
        return content_of(record.get("content"), position=position)
    message = record.get("message")
    return content_of(message.get("content") if isinstance(message, dict)
                      else None, position=position)


def _classify(position, record, notices, final):
    """`(kind, ids, text, extra, at_ms)`, `("unknown", type)` or None."""
    kind = record.get("type")
    if kind == "turn.prompt":
        origin = _origin(record, position)
        if origin in HOST_ORIGINS:
            return None
        text, extra = _body(record, kind, position)
        return (kind, _ids_of(record, position), text, extra,
                _time_ms(record.get("time"), position), ())
    if kind == "prompt.steered":
        ids = _ids_of(record, position)
        text, extra = _body(record, kind, position)
        digest = message_hash(text, extra)
        known = {notice for notice, _ in notices}
        pending = [one for one in ids if one.startswith("task:")
                   and one not in known]
        kept = [one for one in ids if (one, digest) not in notices]
        if pending and not final:
            kept = [one for one in kept if one not in pending]
            return ("pending", kept, text, extra, None, tuple(pending))
        if not kept:
            return None
        return (kind, kept, text, extra,
                _time_ms(record.get("time"), position), ())
    if kind == "context.append_message":
        message = record.get("message")
        if message is None:
            raise _Bad("no-message-object", "an append_message with no message")
        if not isinstance(message, dict):
            raise _Bad("no-message-object",
                       "an append_message whose message is not an object")
        role = message.get("role")
        if not isinstance(role, str) or not role.strip():
            raise _Bad("missing-role", "an append_message whose message has no role")
        if role.casefold() != "user":
            return None
        if _origin(message, position) in HOST_ORIGINS:
            return None
        text, extra = _body(record, kind, position)
        return (kind, _ids_of(record, position), text, extra,
                _time_ms(record.get("time"), position), ())
    if kind == "turn.steer":
        origin = _origin(record, position)
        if origin in HOST_ORIGINS:
            return None
        text, extra = _body(record, kind, position)
        return (kind, _ids_of(record, position), text, extra,
                _time_ms(record.get("time"), position), ())
    if kind == "turn.steer":
        origin = _origin(record, position)
        if origin in HOST_ORIGINS:
            return None
        text, extra = _body(record, kind, position)
        return (kind, [], text, extra,
                _time_ms(record.get("time"), position), ())
    if looks_like_message(record) and not _exempt(record):
        raise _Bad("unknown-shape", "a record this counter does not know")
    return None


def read_log(path, final=False, half_ok=False):
    """The raw user-role count of one log, and every record it cannot read.

    A problem of one record is named in `problems` (position, type, reason, the
    hash of its line — never its text) and the walk goes on; the comparison is
    then a mismatch. A `task:` steer whose notice is not in the log yet is a
    problem while the log grows and a message when it is final; its other ids
    are counted either way. The file itself is the only thing that refuses;
    `half_ok` counts a file whose last line was half up to its last full line.
    """
    path = _checked_path(path)
    raw = _read_bytes(path)
    if not raw:
        raise CountRefused("log_empty", "read_log", str(path))
    records, half = _records_of(raw, path, half_ok=half_ok)
    if not records and half_ok and raw.strip():
        return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw), "records": 0,
                "user_records": 0, "count": 0, "ids": {},
                "doubles": [], "without_id": [], "problems": [],
                "pending": [], "notices": [], "host_activation": 0,
                "half_last_line": half}
    ids = {}
    without_id = []
    problems = {}
    pending = []
    user_records = 0
    activations = 0

    def named(position, record, reason, line_hash):
        problems.setdefault(position, {"position": position,
                                       "type": str(record.get("type")),
                                       "reason": reason,
                                       "line_hash": line_hash})

    notices = _notice_keys(records, named)
    for position, record, line_hash in records:
        if record is None:
            named(position, {"type": ""}, "unreadable-json", line_hash)
            continue
        try:
            shape = _classify(position, record, notices, final)
        except _Bad as exc:
            named(position, record, exc.reason, line_hash)
            continue
        except Exception as exc:
            named(position, record, _reason_of(exc), line_hash)
            continue
        if shape is None:
            try:
                if record.get("type") == "turn.prompt" and _is_activation(record):
                    activations += 1
            except Exception as exc:
                named(position, record, _reason_of(exc), line_hash)
            continue
        kind, message_ids, text, extra, at_ms, waiting = shape
        if kind == "pending":
            pending.append({"position": position,
                            "type": str(record.get("type")),
                            "reason": "pending-notice", "line_hash": line_hash})
            if not message_ids:
                continue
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
            "without_id": without_id,
            "problems": [problems[key] for key in sorted(problems)],
            "pending": pending, "notices": sorted(notices),
            "host_activation": activations, "half_last_line": half}


def _is_activation(record):
    origin = record.get("origin")
    return isinstance(origin, dict) and origin.get("kind") == ACTIVATION


def compare(log, stored, excused=()):
    """The log's ids and hashes against the store's; never by total.

    `stored` is `{id: hash}` (or a set of ids, when only the ids are known). A
    stored id whose hash is not among the log's hashes for that id is
    `text_changed`: the log carries other text, which is never skipped. `excused`
    is the ids a settlement says the rewrite lost and the store holds: they are
    left out of the comparison by name, never silently.
    """
    counted = {str(key): value for key, value in
               (stored.items() if isinstance(stored, dict) else
                ((one, None) for one in stored))}
    excused = {str(one) for one in excused or ()}
    logged = set(log["ids"])
    notices = {tuple(pair) for pair in log.get("notices") or ()}
    late_notices = sorted(
        key for key, value in counted.items()
        if value is not None and key not in logged
        and key.startswith("task:") and (key, value) in notices)
    missing_in_store = sorted(logged - set(counted))
    missing_in_log = sorted(set(counted) - logged - set(late_notices) - excused)
    text_changed = sorted(
        key for key, value in counted.items()
        if value is not None and key in log["ids"]
        and value not in log["ids"][key])
    double = list(log["doubles"])
    problems = list(log["problems"])
    without_id = list(log["without_id"])
    pending = list(log.get("pending") or ())
    return {"missing_in_store": missing_in_store,
            "missing_in_log": missing_in_log,
            "text_changed": text_changed, "double": double,
            "without_id": without_id, "problems": problems, "pending": pending,
            "late_notices": late_notices,
            "excused": sorted(excused & set(counted)),
            "records": log["user_records"], "distinct": log["count"],
            "log_count": log["count"], "store_count": len(counted),
            "match": not (missing_in_store or missing_in_log or text_changed
                          or double or problems or without_id)}


def _destination(folder, source, digest):
    return Path(folder) / ("%s.%s" % (source.name, digest))


#: STO-4's staging folder, **inside** the custody root. A sibling of the root lies
#: on the parent's volume, not custody's (a junction or a mount makes `os.replace`
#: cross a volume), and with the custody root at a drive root the sibling became
#: drive-relative (`C:.staging`) while the sweep globbed the drive itself. Inside
#: the root, the folder is on custody's own volume whatever the root is; custody's
#: readers never list the root -- they scan the folders a note or a row names --
#: and backup and export read the store's folders and the rows, never this one.
#: A root this folder cannot be made in is refused by name (`staging_unusable`).
STAGING_DIR = ".staging"
#: A staged file younger than this may belong to a close still in flight; one
#: older is a dead close's (a killed or hung governor) and the sweep removes it.
STAGING_AGE_S = 600.0
#: The staging files this process is writing right now: its sweep never takes them.
_IN_FLIGHT = set()


def staging_folder(custody_dir):
    """This project's own staging folder, inside its custody root, or a refusal.

    The root is the project's; the sweep and the staging look only here, never at
    a sibling, never at the root's parent. A root that cannot hold the folder --
    a file where the root should be, a refused write -- is refused by name.
    """
    folder = Path(custody_dir) / STAGING_DIR
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CountRefused("staging_unusable", "copy_to_custody",
                           f"{folder}: {type(exc).__name__}") from None
    if not folder.is_dir():
        raise CountRefused("staging_unusable", "copy_to_custody",
                           f"{folder}: not a folder")
    return folder


def _staging_path(custody_dir, session):
    """One name per **close**: the session's path name plus a part no other close
    shares (r19: the name is case-folded, so two case twins cannot collide)."""
    return staging_folder(custody_dir) / ("%s.%d-%s.log" % (
        path_name(session), os.getpid(), uuid.uuid4().hex[:12]))


#: A session id is **one path component** of the custody tree: the folder under
#: the root, the staging file's name, and the marker's file name all come from
#: it. Letters, digits, `-`, `_` and `.` only; never `.`/`..`, never leading or
#: trailing `.` (the staging folder is `.staging`), no reserved Windows device
#: name, and no longer than this.
SESSION_ID_MAX = 128
_SESSION_CHARS = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + ["COM%d" % number for number in range(1, 10)]
    + ["LPT%d" % number for number in range(1, 10)])


def session_component(sid, call="copy_to_custody"):
    """The session id as **one path component**, or a refusal by name.

    `../escape` walks out of the custody root (where the agent can write, which
    is the one thing custody prevents), `.staging` writes a "copy" into the
    folder no custody reader scans, and `CON` cannot be a folder on this
    platform. One rule, every caller: `copy_to_custody`, `close_session`, the
    marker the tick reads, and `Governor.end_session`.
    """
    text = _text(sid, call, "session id")
    why = None
    if len(text) > SESSION_ID_MAX:
        why = "is longer than %d characters" % SESSION_ID_MAX
    elif text in (".", ".."):
        why = "is a parent, not a folder of its own"
    elif text.startswith("."):
        why = ("starts with '.', which is the staging folder's own name or a "
               "hidden name")
    elif text.endswith("."):
        why = "ends with '.'"
    elif not _SESSION_CHARS.match(text):
        why = "is not letters, digits, '-', '_' and '.' only"
    elif text.split(".", 1)[0].upper() in _RESERVED_NAMES:
        why = "is a reserved device name on this platform"
    if why:
        raise CountRefused(
            ifc.REQUEST_INVALID, call,
            "the session id %r %s: a session is one path component of the "
            "custody tree" % (text[:80], why))
    return text


def path_name(sid, call="copy_to_custody"):
    """The id as the **name of a path** (STO-4 r19): case has no twins.

    The custody folder and the marker file are looked up on a case-insensitive
    volume, where `ABC` and `abc` are one folder and one file: two sessions would
    share the evidence, and the second marker would overwrite the first
    (`second-s4e.md` finding 1). A lower-case id is its own name; an id with a
    capital is the lower-case id plus a short digest of the **original**, so the
    two names differ on every volume and a name is one path component again.
    """
    text = session_component(sid, call)
    if text == text.lower():
        return text
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return "%s-%s" % (text.lower(), digest[:12])


def exact_child(folder, name):
    """`folder/name` only when the name on disk is letter for letter `name`.

    A case-insensitive volume answers `is_dir()`/`is_file()` for a twin's name:
    `(root / "ABC").is_dir()` is True when only `abc` exists, so an old name
    asked for that way hands one session another's folder or marker (the lead's
    r20 finding). The old name counts only when `os.scandir` lists it exactly.
    """
    try:
        with os.scandir(sweeper.extended_path(folder)) as walk:
            for entry in walk:
                if entry.name == name:
                    return Path(folder) / name
    except OSError:
        return None
    return None


def _session_folder(custody_dir, session):
    """The folder this session's copy goes in: its path name, or the literal one
    a close made before r19 (a capital id's existing folder is found, not lost)."""
    root = Path(custody_dir)
    named = root / path_name(session)
    literal = root / session
    if os.path.normcase(str(named)) == os.path.normcase(str(literal)):
        return named
    old = exact_child(root, session)
    if not named.exists() and old is not None and old.is_dir():
        return literal
    return named


def _lock_path(staging):
    return Path(str(staging) + ".lock")


def _hold(staging):
    """The lock file a close holds open, so no sweep can take its staged file.

    A module set of paths is one process's; another process's live close is
    found by the lock it holds, not by a clock. On Windows the lock is a byte
    range on the open file and every other process's attempt to take it fails;
    elsewhere it is `flock`.
    """
    lock = _lock_path(staging)
    try:
        handle = open(sweeper.extended_path(lock), "a+b")
    except OSError as exc:
        raise CountRefused("staging_unusable", "copy_to_custody",
                           f"{lock}: {type(exc).__name__}") from None
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise CountRefused("staging_held", "copy_to_custody",
                           f"{lock}: another close holds it "
                           f"({type(exc).__name__})") from None
    return handle


def _release(handle, lock=None):
    """Let go of a lock handle, drop the lock file; a gone one is fine."""
    if handle is None:
        return None
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass
    if lock is not None:
        try:
            os.unlink(sweeper.extended_path(lock))
        except OSError:
            pass


def _can_take(staging, *, now, max_age_s):
    """Can a sweep take this staged file? Only when no close holds its lock."""
    if os.path.abspath(str(staging)) in _IN_FLIGHT:
        return False
    try:
        age = float(now) - os.stat(sweeper.extended_path(staging)).st_mtime
    except OSError:
        return False
    if age < float(max_age_s):
        return False
    try:
        handle = _hold(staging)
    except CountRefused:
        return False
    _release(handle, _lock_path(staging))
    return True


def sweep_staging(custody_dir, *, now=None, max_age_s=STAGING_AGE_S):
    """Remove a dead close's staged file; never one a close is writing now.

    The governor's start and every tick call this for its own project's folder
    only: a close killed between staging and its outcome leaves a file that no
    `_discard` reaches, and nothing else would ever remove it. A close still
    running is found by **its lock**, not by a clock: a file this process writes
    is skipped by name, one another process holds is skipped because its lock
    cannot be taken, and the age stays as the second condition -- a file whose
    close died is taken only after `STAGING_AGE_S`. Returns the paths it removed.
    """
    folder = Path(custody_dir) / STAGING_DIR
    if not folder.is_dir():
        return []
    moment = time.time() if now is None else float(now)
    removed = []
    for one in sorted(folder.glob("*.log")):
        if not _can_take(one, now=moment, max_age_s=max_age_s):
            continue
        try:
            os.unlink(sweeper.extended_path(one))
        except OSError:
            continue
        removed.append(os.path.abspath(str(one)))
    # a lock file whose log is gone is a dead close's too: taken only when it is
    # old and nobody holds it, so a close that has not written its log yet is safe
    for one in sorted(folder.glob("*.lock")):
        log = Path(str(one)[:-len(".lock")])
        if log.exists():
            continue
        try:
            age = moment - os.stat(sweeper.extended_path(one)).st_mtime
        except OSError:
            continue
        if age < float(max_age_s):
            continue
        try:
            handle = _hold(log)
        except CountRefused:
            continue
        _release(handle, one)
    return removed


def _place(staging, destination):
    """Put the scanned staging file into custody without ever replacing one.

    r39 (STO-3#0, audit-jb16 a): `os.replace` clobbered a file that appeared at
    the name between the copy's own checks and the move -- and the name is the
    digest of exactly these bytes, so a file already there is either the same
    copy or damaged evidence that must never be overwritten. A hard link fails
    when the target exists (on every platform, Windows included) where a rename
    or a replace would take it, so the place is the one step that decides:

      * nothing there: link it in, and the caller's own discard removes the
        staged path (the bytes are one file, two names, for a moment);
      * the same bytes: the same copy -- reused, nothing moved;
      * other bytes: refused by name (`custody_copy_exists`), the file that is
        there stays byte for byte.

    A kill between the link and the discard leaves the staged path for the
    sweep, exactly as every other refused or half-finished close does.
    """
    staged_digest = _digest_of(staging)
    try:
        os.makedirs(sweeper.extended_path(destination.parent), exist_ok=True)
    except OSError as exc:
        raise CountRefused("custody_unwritable", "copy_to_custody",
                           f"{destination}: {type(exc).__name__}") from None
    try:
        os.link(sweeper.extended_path(staging), sweeper.extended_path(destination))
    except FileExistsError:
        return _reused_or_refused(destination, staged_digest)
    except OSError as exc:
        raise CountRefused("custody_unwritable", "copy_to_custody",
                           f"{destination}: {type(exc).__name__}") from None
    return "placed"


def _reused_or_refused(destination, staged_digest):
    """A file already at the digest's name: the same copy, or refused by name."""
    try:
        with open(sweeper.extended_path(destination), "rb") as stream:
            existing = stream.read()
    except OSError as exc:
        raise CountRefused("custody_unwritable", "copy_to_custody",
                           f"{destination}: {type(exc).__name__}") from None
    if hashlib.sha256(existing).hexdigest() != staged_digest:
        raise CountRefused(
            "custody_copy_exists", "copy_to_custody",
            f"{destination} holds other bytes; custody is append-only")
    return "reused"


def _digest_of(path):
    """The bytes of a staged file, as the place will see them."""
    try:
        with open(sweeper.extended_path(path), "rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest()
    except OSError as exc:
        raise CountRefused("staging_unreadable", "copy_to_custody",
                           f"{path}: {type(exc).__name__}") from None


def _discard(staging):
    """Remove a staging file; one already gone is the answer (a kill, a reuse)."""
    try:
        os.unlink(sweeper.extended_path(staging))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CountRefused("custody_unwritable", "copy_to_custody",
                           f"{staging}: {type(exc).__name__}") from None


def _discard_quiet(staging):
    """The same, in a `finally`: a failure here never masks the close's own."""
    try:
        os.unlink(sweeper.extended_path(staging))
    except OSError:
        return None


def _withheld(source, digest, size, info, *, why, incident=None, detail="",
              rules=()):
    """The copy record of bytes custody does not hold (STO-4).

    It names the host's own log and the bytes' digest -- never the hit's text --
    and the close still happens: the comparison and the counts are the close's,
    the copy is withheld.
    """
    if info is not None:
        # the bytes counted are the host's own log's, read from the staging
        # copy; the record names the artifact, not a file that is gone
        info = dict(info, path=str(source))
    return {"id": None, "path": str(source), "sha256": digest, "bytes": size,
            "reused": False, "count": info,
            "withheld": {"state": "withheld", "incident": incident,
                         "why": why, "detail": str(detail)[:400],
                         "rules": list(rules or ())}}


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


def _prefix_matches(raw, base):
    """The base's bytes are a prefix of the new bytes, by the bytes themselves.

    The comparison is the row's byte count hashed, so the old file is not
    needed; a base whose last line was half is compared up to its last full
    line, because the host cuts that line and writes on.
    """
    size = base.get("bytes")
    if size is None:
        return True
    if hashlib.sha256(raw[:size]).hexdigest() == base.get("sha256"):
        return True
    old = None
    path = base.get("path")
    if path:
        try:
            with open(sweeper.extended_path(path), "rb") as stream:
                old = stream.read()
        except OSError:
            old = None
    if old is None:
        return False
    if raw.startswith(old):
        return True
    if old.endswith(b"\n"):
        return False
    cut = old.rfind(b"\n") + 1
    if cut <= 0:
        return False
    try:
        json.loads(old[cut:].decode("utf-8"))
    except (UnicodeError, ValueError):
        return raw[:cut] == old[:cut]
    return False


def _remove_temp_prefixes(folder, raw):
    """A `.tmp-` file whose bytes are a prefix of the copy that is there goes.

    The folder is listed through its extended-length form, so a deep custody
    folder is read like any other.
    """
    try:
        entries = sorted(os.scandir(sweeper.extended_path(folder)),
                         key=lambda one: one.name)
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(".tmp-"):
            continue
        try:
            if entry.is_file():
                with open(entry.path, "rb") as stream:
                    prefix = stream.read()
                if raw.startswith(prefix):
                    os.unlink(entry.path)
        except OSError:
            continue


def _mark_rewrite(control_conn, session, old_sha256, new_sha256, new_bytes,
                  new_path, old_path, at=None):
    """Record an unsettled rewrite: every later pass is incomplete until one."""
    stamp = _stamp(at)
    try:
        control_conn.execute("BEGIN IMMEDIATE")
        try:
            control_conn.execute(
                "INSERT INTO session_counts(sid, at, owner_messages, "
                "governor_prompts, unattributed, mismatch, oracle_source) "
                "VALUES(?, ?, 0, 0, 0, 1, 'log_rewritten')", (session, stamp))
            revision = ledger.Ledger(conn=control_conn).current_revision(
                control_conn, "session", session)
            _control_event(
                control_conn, session, "log_rewritten",
                {"control": "log_rewritten", "old_sha256": old_sha256,
                 "new_sha256": new_sha256, "bytes": new_bytes,
                 "path": new_path, "old_path": old_path},
                None, stamp,
                event_id="log_rewritten:%s:%d" % (session, revision + 1))
            control_conn.execute("COMMIT")
        except BaseException:
            try:
                control_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("copy_to_custody", exc) from None


def _control_event(control_conn, session, control, payload, actor, stamp,
                   event_id):
    """One `note` event of the control store, chained by the one Ledger."""
    if control_conn.execute("SELECT 1 FROM events WHERE id=?",
                            (event_id,)).fetchone():
        return event_id
    store = ledger.Ledger(conn=control_conn)
    revision = store.current_revision(control_conn, "session", session)
    try:
        store.append(control_conn, ifc.Event(
            event_id=event_id, kind="note", entity_type="session",
            entity_id=session, at=stamp, actor=actor, payload=payload),
            revision)
    except ifc.InterfaceRefused as exc:
        raise CountRefused(exc.code, "settle_rewrite", exc.detail) from None
    return event_id


def _last_control_event(control_conn, session, control):
    """The newest `note` event of this control, with its payload decoded."""
    try:
        rows = control_conn.execute(
            "SELECT * FROM events WHERE entity_type='session' AND entity_id=? "
            "AND kind='note' ORDER BY seq DESC", (session,)).fetchall()
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("control") == control:
            item = dict(row)
            item["payload"] = payload
            return item
    return None


def _closed_copy(control_conn, session):
    """THE CLOSED COPY: the copy of the last close, by event seq, or None.

    A close whose copy was **withheld** (STO-4: a hit, or a scan that could not
    be made) keeps no copy, so its event is not a closed copy: it records the
    host's own log path for the record, and returning it would make `_newest_copy`
    and `_custody_folders` treat the agent's own folder as custody.
    """
    event = _last_control_event(control_conn, session, "closed_copy")
    if event is None:
        return None
    payload = event["payload"]
    if payload.get("state") == "withheld" or not payload.get("sha256"):
        return None
    return {"id": payload.get("id") or "closed:%s" % payload["sha256"],
            "path": payload.get("path"), "sha256": payload["sha256"],
            "bytes": payload.get("bytes"), "seq": event["seq"],
            "at": event["at"]}


def _unsettled_rewrite(control_conn, session):
    """The newest rewrite event that no settlement has answered yet, or None."""
    rewrite = _last_control_event(control_conn, session, "log_rewritten")
    if rewrite is None:
        return None
    settle = _last_control_event(control_conn, session, "settle_rewrite")
    if settle is not None and settle["seq"] > rewrite["seq"]:
        return None
    return rewrite


def _settlement(control_conn, session):
    """The settlement in force: later by seq than every rewrite."""
    if _unsettled_rewrite(control_conn, session) is not None:
        return None
    return _last_control_event(control_conn, session, "settle_rewrite")


def _lost_ids(old_path, new_path):
    """The `(id, hash)` pairs the old copy holds and the settled one does not."""
    try:
        old_log = host_log.read(old_path, final=True, half_ok=True)
        new_log = host_log.read(new_path, final=True, half_ok=True)
    except host_log.LogRefused as exc:
        raise CountRefused(exc.code, "settle_rewrite", exc.detail) from None

    def table(log):
        out = {}
        for message in log.messages:
            for msg_id in message.ids:
                out.setdefault(msg_id, set()).add(message.hash)
        return out

    old, new = table(old_log), table(new_log)
    lost = []
    for msg_id in sorted(old):
        for digest in sorted(old[msg_id] - new.get(msg_id, set())):
            lost.append({"id": msg_id, "sha256": digest})
    return lost


def settle_rewrite(control_conn, sid, actor, reason, *, at=None):
    """The one way back: a person accepts the rewritten log as the base.

    It is the only thing that clears a `log_rewritten`. The event carries both
    hashes, the old copy's path, the actor and the reason, and the ids only the
    old copy holds (`lost`); both copies stay. From then on the log that stands
    now is the base of the prefix rule, and the pass is incomplete until a close
    of that log or of its extension.
    """
    session = _text(sid, "settle_rewrite", "session id")
    who = _text(actor, "settle_rewrite", "actor")
    why = _text(reason, "settle_rewrite", "reason")
    stamp = _stamp(at)
    try:
        known = control_conn.execute("SELECT 1 FROM sessions WHERE sid=?",
                                     (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal("settle_rewrite", exc) from None
    if known is None:
        raise CountRefused(
            ifc.REQUEST_NOT_BOUND, "settle_rewrite",
            f"session {session} is not in the register; there is no rewrite to "
            f"settle")
    try:
        control_conn.execute("BEGIN IMMEDIATE")
        try:
            pending = _unsettled_rewrite(control_conn, session)
            if pending is None:
                raise CountRefused(
                    ifc.REQUEST_NOT_BOUND, "settle_rewrite",
                    f"session {session} has no unsettled rewrite")
            payload = pending["payload"]
            new = payload.get("new_sha256")
            old = payload.get("old_sha256")
            size = payload.get("bytes")
            new_path = payload.get("path")
            old_path = payload.get("old_path")
            for name, path in (("rewritten", new_path), ("old", old_path)):
                if not path or not os.path.exists(sweeper.extended_path(path)):
                    raise CountRefused(
                        ifc.REQUEST_NOT_BOUND, "settle_rewrite",
                        f"the {name} copy of the rewrite has no file to read")
            lost = _lost_ids(old_path, new_path)
            revision = ledger.Ledger(conn=control_conn).current_revision(
                control_conn, "session", session)
            event_id = "settle_rewrite:%s:%d" % (session, revision + 1)
            _control_event(
                control_conn, session, "settle_rewrite",
                {"control": "settle_rewrite", "old_sha256": old,
                 "new_sha256": new, "bytes": size, "path": new_path,
                 "old_path": old_path, "actor": who, "reason": why,
                 "lost": lost},
                who, stamp, event_id)
            control_conn.execute("COMMIT")
        except BaseException:
            try:
                control_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("settle_rewrite", exc) from None
    return {"session": session, "at": stamp, "actor": who, "reason": why,
            "old_sha256": old, "new_sha256": new, "bytes": size,
            "old_path": old_path, "new_path": new_path, "lost": lost,
            "event_id": event_id}


def _plain_prefix(text):
    """A leading `\\\\?\\UNC\\` or `\\\\?\\` turned back into the plain form.

    A share keeps its UNC form: `\\\\?\\UNC\\srv\\share` is `\\\\srv\\share`.
    """
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[len("\\\\?\\UNC\\"):]
    while text.startswith("\\\\?\\"):
        text = text[4:]
    return text


def _real_path(path):
    """The one real path: junction, 8.3, dots, case, prefix and share all give one text."""
    text = _plain_prefix(str(path))
    real = os.path.realpath(sweeper.extended_path(text))
    return _plain_prefix(real).rstrip("\\/") or real


def _same_folder(one, two):
    """One folder, however it is spelled: compared on the real path."""
    return os.path.normcase(_real_path(one)) == os.path.normcase(_real_path(two))


def _prepare_folder(folder):
    """Make the folder, prove it can be written, and return its real path.

    A folder that cannot be made or written refuses here, before any note; a
    junction, an 8.3 or a dotted spelling all end in the same real text. The
    proof's own file is empty and goes with `os.remove`, so a caller's patched
    `os.unlink` (a test of a copy temp that stays) does not keep it; if a crash
    does, it is a `.tmp-` file whose empty bytes are a prefix of any copy, and
    the next close removes it.
    """
    try:
        os.makedirs(sweeper.extended_path(folder), exist_ok=True)
        real = _real_path(folder)
        probe = os.path.join(sweeper.extended_path(real),
                             ".tmp-probe-%s" % uuid.uuid4().hex)
        try:
            with open(probe, "wb"):
                pass
        finally:
            if os.path.exists(probe):
                os.remove(probe)
    except OSError as exc:
        raise CountRefused("custody_unwritable", "copy_to_custody",
                           f"{folder}: {type(exc).__name__}") from None
    return real


def _folder_state(folder):
    """`(state, why)`: 'gone', 'unreadable' or 'there'.

    A drive or a share that is away for a moment raises `FileNotFoundError` too,
    so the root is asked: only a folder absent under a root that is there is
    gone. Everything else that cannot be read is 'unreadable' — the pass names
    it and a note over it is kept.
    """
    try:
        os.stat(sweeper.extended_path(folder))
    except FileNotFoundError:
        root = os.path.splitdrive(str(folder))[0]
        if not root:
            return "unreadable", "FileNotFoundError"
        probe = root if root.endswith("\\") else root + "\\"
        try:
            os.stat(sweeper.extended_path(probe))
        except OSError as exc:
            return "unreadable", type(exc).__name__
        return "gone", "FileNotFoundError"
    except OSError as exc:
        return "unreadable", type(exc).__name__
    return "there", ""


def _folder_holds_nothing(folder):
    """True only when the folder is gone, or is listed with no file in it.

    A folder that exists and cannot be read now is **not** empty: the note
    stays and a close into another folder refuses by name.
    """
    state, _ = _folder_state(folder)
    if state == "gone":
        return True
    if state == "unreadable":
        return False
    try:
        entries = os.scandir(sweeper.extended_path(folder))
    except OSError:
        return False
    with entries:
        for entry in entries:
            try:
                if entry.is_file():
                    return False
            except OSError:
                return False
    return True


def _folder_named_by_a_row(control_conn, session, folder):
    """True when a copy row of this session names this folder."""
    try:
        rows = [row["path"] for row in control_conn.execute(
            "SELECT path FROM host_log_copies WHERE sid=?", (session,))]
    except sqlite3.Error as exc:
        raise _store_refusal("copy_to_custody", exc) from None
    return any(_same_folder(Path(path).parent, folder) for path in rows)


def _custody_folder_notes(control_conn, session):
    """The folder of every custody_folder note of this session, oldest first."""
    try:
        rows = control_conn.execute(
            "SELECT payload FROM events WHERE entity_type='session' "
            "AND entity_id=? AND kind='note' ORDER BY seq", (session,)).fetchall()
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(payload, dict) \
                or payload.get("control") != "custody_folder":
            continue
        if payload.get("folder"):
            yield payload["folder"]


def _recorded_custody_folders(control_conn, session):
    """Every distinct folder a custody_folder note records, for the pass."""
    out, seen = [], set()
    for folder in _custody_folder_notes(control_conn, session):
        key = os.path.normcase(_real_path(folder))
        if key not in seen:
            seen.add(key)
            out.append(folder)
    return out


def _recorded_custody_folder(control_conn, session):
    """The folder in force before a close: the last note, or None (older rows)."""
    folder = None
    for folder in _custody_folder_notes(control_conn, session):
        pass
    return folder


def _custody_folder_in_force(control_conn, session, call="copy_to_custody"):
    """The recorded folder; for an older tree, the folder of its first row."""
    folder = _recorded_custody_folder(control_conn, session)
    if folder is not None:
        return folder
    try:
        row = control_conn.execute(
            "SELECT path FROM host_log_copies WHERE sid=? "
            "ORDER BY copied_at, id LIMIT 1", (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal(call, exc) from None
    return None if row is None else str(Path(row["path"]).parent)


def _record_custody_folder(control_conn, session, folder, stamp):
    """Record the one folder of a session, inside the caller's write unit."""
    revision = ledger.Ledger(conn=control_conn).current_revision(
        control_conn, "session", session)
    _control_event(control_conn, session, "custody_folder",
                   {"control": "custody_folder", "folder": folder}, None, stamp,
                   event_id="custody_folder:%s:%d" % (session, revision + 1))


def copy_to_custody(control_conn, sid, log_path, custody_dir, *, at=None,
                    reader=None, screen=None):
    """Copy the log into custody under its digest; record the copy.

    The newest previous copy of this session must be a prefix of the new bytes:
    an agent-written log grows, and a log that changed inside is `log_rewritten`
    with both copies kept.

    STO-4: `screen` is required. The bytes are written to a **staging file inside
    this project's own staging folder** (`<custody>/.staging`, on custody's own
    volume, read by no custody reader), `screen` reads exactly those bytes, the
    bytes are hashed again **right before the place**, and only then are they
    moved into custody under their digest. A hit, a scan that could not be made,
    or a staged file that is no longer those bytes leaves nothing in custody and
    the caller is told the copy is withheld: the incident id, the digest and the
    host's own log path, never the hit's text. A place that fails removes the
    staging file and names the failure, so the next tick tries the close again.
    """
    session = session_component(sid, "copy_to_custody")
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
    if screen is None:
        # STO-4: nothing enters custody unscanned. A caller that names no
        # screener has no refusal to trip over otherwise (audit finding 7).
        raise CountRefused(
            "scan_required", "copy_to_custody",
            "no screener was named: nothing is placed in custody unscanned")
    digest = hashlib.sha256(raw).hexdigest()

    # STO-4: one staging file per close, in this project's own folder; the lock
    # file beside it is held open, so no sweep elsewhere can take it; the screen
    # reads these bytes, the bytes are hashed again, then they are placed.
    staging = _staging_path(custody_dir, session)
    handle = os.path.abspath(str(staging))
    _IN_FLIGHT.add(handle)
    holder = None
    try:
        _write_copy(staging, raw, source)
        holder = _hold(staging)
        info = None
        role_counts = None
        try:
            info = read_log(staging, final=True)
            role_counts = json.dumps({"records": info["records"],
                                      "user_records": info["user_records"],
                                      "distinct_ids": info["count"]},
                                     sort_keys=True)
        except CountRefused as exc:
            role_counts = json.dumps({"refused": exc.code}, sort_keys=True)
        outcome = screen(str(staging)) or {}
        if not isinstance(outcome, dict) or outcome.get("state") != "clean":
            return _withheld(
                source, digest, len(raw), info,
                why=outcome.get("code") or (
                    "hit" if outcome.get("state") == "incident" else "scan_refused"),
                incident=outcome.get("incident"),
                detail=outcome.get("detail") or "", rules=outcome.get("rules"))
        try:
            placed = _digest_of(staging)
        except CountRefused as exc:
            return _withheld(source, digest, len(raw), info, why=exc.code,
                             detail=exc.detail or "")
        if placed != digest:
            return _withheld(
                source, digest, len(raw), info, why="staging_changed",
                detail="the staged file is not the bytes that were read and "
                       "screened; nothing was placed")

        destination = None
        folder = _prepare_folder(_session_folder(custody_dir, session))
        destination = _destination(folder, source, digest)
        stamp = _stamp(at)
        try:
            control_conn.execute("BEGIN IMMEDIATE")
            try:
                in_force = _custody_folder_in_force(control_conn, session)
                if in_force is None:
                    _record_custody_folder(control_conn, session, folder, stamp)
                elif not _same_folder(in_force, folder):
                    if _folder_holds_nothing(in_force) and not _folder_named_by_a_row(
                            control_conn, session, in_force):
                        _record_custody_folder(control_conn, session, folder,
                                               stamp)
                    else:
                        raise CountRefused(
                            "custody_folder_changed", "copy_to_custody",
                            f"the custody folder of session {session} is "
                            f"{_real_path(in_force)}; a close writes only there")
                control_conn.execute("COMMIT")
            except BaseException:
                try:
                    control_conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except sqlite3.Error as exc:
            raise _store_refusal("copy_to_custody", exc) from None

        # r39: the place decides atomically -- no exists check before it, so a
        # file appearing in the window is met by the link, never by a replace
        reused = _place(staging, destination) == "reused"
    finally:
        # STO-4 r18: one way out, so every path that does not place -- a hit, a
        # scan that could not be made, a staged file that changed, a folder that
        # cannot be made, a refused place, a raise of any kind -- leaves no
        # staged bytes behind. A placed file is already gone, so it is a no-op.
        _release(holder, _lock_path(staging))
        _IN_FLIGHT.discard(handle)
        _discard_quiet(staging)

    _remove_temp_prefixes(Path(destination).parent, raw)
    if info is not None:
        # the count read the staged bytes, which are now this file: the record
        # names the copy that is kept, never the staging path that no longer is
        info = dict(info, path=str(destination))

    closed = _closed_copy(control_conn, session)
    settlement = _settlement(control_conn, session)
    bases = []
    if settlement is not None and (
            closed is None or settlement["seq"] > closed["seq"]):
        payload = settlement["payload"]
        bases = [{"id": "settled:%s" % payload.get("new_sha256"),
                  "path": payload.get("path"),
                  "sha256": payload.get("new_sha256"),
                  "bytes": payload.get("bytes")}]
    elif closed is not None:
        bases = [closed]
    else:
        try:
            bases = [dict(row) for row in control_conn.execute(
                "SELECT id, path, sha256, bytes FROM host_log_copies "
                "WHERE sid=?", (session,))]
        except sqlite3.Error as exc:
            raise _store_refusal("copy_to_custody", exc) from None
    for base in bases:
        if base.get("bytes") is None or base.get("sha256") is None:
            continue
        if not _prefix_matches(raw, base):
            _mark_rewrite(control_conn, session, base.get("sha256"), digest,
                          len(raw), str(destination), base.get("path"), at)
            raise CountRefused(
                "log_rewritten", "copy_to_custody",
                f"the last copy {base.get('id')} is not a prefix of the new "
                f"bytes; both copies are kept and the rewrite is recorded")

    row_id = "copy:%s:%s" % (session, digest)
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
            elif not (_same_folder(row["path"], destination)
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
                  at=None, reader=None, screen=None):
    """The session-end moment: copy, count on the copy, record the comparison.

    S7a calls `owner_input.capture(..., final=True)` **before** this: the close
    counts what the store holds against the copy, so a message the final capture
    has not stored yet is a named difference, not a message the close invents.

    STO-4: `screen` is handed the staging path of the bytes just read and answers
    `{"state": "clean"}` or the incident; a copy that is not clean is withheld —
    `copy` says so, `closed_copy` is still recorded once (so the close is not
    repeated), and the comparison is still computed: the lane must not hang.

    The `session_counts` row means, for S7a: `owner_messages` is the rows of the
    session attributed to the owner, `governor_prompts` the rows attributed to
    the governor, `unattributed` the rest — and **their sum is the store's count,
    the number the oracle is compared with**. `mismatch` is 1 when that by-id
    comparison fails, and 0 only when it holds.
    """
    session = session_component(sid, "close_session")
    copy = copy_to_custody(control_conn, session, log_path, custody_dir,
                           at=at, reader=reader, screen=screen)
    info = copy["count"] if copy["count"] is not None \
        else read_log(copy["path"], final=True)
    try:
        stored = {row["message_id"]: row["text_hash"] for row in
                  trace_conn.execute(
                      "SELECT message_id, text_hash FROM owner_messages "
                      "WHERE session_id=?", (session,))}
        attribution = {"governor": 0, "owner": 0, "unattributed": 0}
        for row in trace_conn.execute(
                "SELECT attribution, COUNT(*) FROM owner_messages "
                "WHERE session_id=? GROUP BY attribution", (session,)):
            attribution[row[0]] = row[1]
    except sqlite3.Error as exc:
        raise _store_refusal("close_session", exc) from None
    comparison = compare(info, stored)
    stamp = _stamp(at)
    held = copy.get("withheld")
    event_payload = {"control": "closed_copy", "id": copy["id"],
                     "sha256": copy["sha256"], "bytes": copy["bytes"],
                     "path": copy["path"]}
    if held:
        event_payload.update({"state": "withheld",
                              "incident": held.get("incident"),
                              "why": held.get("why")})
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
            revision = ledger.Ledger(conn=control_conn).current_revision(
                control_conn, "session", session)
            _control_event(
                control_conn, session, "closed_copy", event_payload,
                None, stamp,
                event_id="closed_copy:%s:%d" % (session, revision + 1))
            control_conn.execute("COMMIT")
        except BaseException:
            try:
                control_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("close_session", exc) from None
    returned = {key: copy[key] for key in
                ("id", "path", "sha256", "bytes", "reused")}
    if held:
        returned.update({"state": "withheld", "incident": held.get("incident"),
                         "why": held.get("why")})
    return {"copy": returned,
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
    """THE CLOSED COPY: the copy of the last close, by event seq; never copied_at."""
    return _closed_copy(control_conn, session)


def _latest_count(control_conn, session):
    try:
        row = control_conn.execute(
            "SELECT * FROM session_counts WHERE sid=? "
            "ORDER BY at DESC LIMIT 1", (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    return dict(row) if row is not None else None


def _control_prompts(control_conn, session):
    """The governor's own prompts for one session, from its control store (LED-6).

    The session's `trace.db` is the agent's; the record of what the governor sent
    is here. Returns how many prompt events the record holds for the session and
    the prompts they name: one entry per prompt id, from the host's own answer
    that it was taken, and an id whose event names no text hash attributes
    nothing (R24).
    """
    try:
        rows = control_conn.execute(
            "SELECT payload FROM events WHERE entity_type='prompt' "
            "ORDER BY seq").fetchall()
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    events, out = 0, {}
    for row in rows:
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if not isinstance(body, dict) or str(body.get("sid")) != session:
            continue
        events += 1
        prompt_id = str(body.get("prompt_id") or "")
        digest = body.get("text_sha256")
        if not prompt_id or not isinstance(digest, str) \
                or not _SHA256.match(digest) or body.get("state") != "sent":
            continue
        out[prompt_id] = {"id": prompt_id, "text_sha256": str(digest),
                          "session": session, "at": body.get("at")}
    return events, [out[prompt_id] for prompt_id in sorted(out)]


def _trace_prompts(conn, session):
    """This session's own prompt rows, for a session the record knows nothing of."""
    return [{"id": row["prompt_id"], "text_sha256": row["text_hash"],
             "session": session, "at": row["at"]}
            for row in conn.execute(
                "SELECT prompt_id, text_hash, at FROM governor_prompts "
                "WHERE session_id=? ORDER BY prompt_id", (session,))]


def _coverage_record(control_conn, session, conn, covered, unread, prompts):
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
    # the trace's own prompt rows are an output, never the count's source: a row
    # the governor's record does not name, or names with another text, is said
    # out loud and attributes nothing here (R20/R24)
    recorded = {one["id"]: one["text_sha256"] for one in prompts}
    notes = []
    for row in conn.execute(
            "SELECT prompt_id, text_hash, session_id FROM governor_prompts "
            "WHERE session_id=?", (session,)):
        if row["prompt_id"] not in recorded:
            notes.append("session %s: the trace names prompt %s the governor's "
                         "record does not; it attributes nothing"
                         % (session, row["prompt_id"]))
        elif recorded[row["prompt_id"]] != row["text_hash"]:
            notes.append("session %s: the trace's row for prompt %s carries "
                         "another text; the governor's record's hash is used"
                         % (session, row["prompt_id"]))
    entry = {"session": session, "captured_ids": stored,
             "covered_ids": sorted(covered),
             "unread": [{"id": key, "reason": value}
                        for key, value in sorted(stored_unread.items())]}
    return entry, prompts, notes


def _copy_rows(control_conn, session):
    """`(reasons, rows)`: a row's file must be there and hash to the row."""
    reasons = []
    try:
        rows = [dict(row) for row in control_conn.execute(
            "SELECT id, path, sha256, bytes FROM host_log_copies WHERE sid=?",
            (session,))]
    except sqlite3.Error as exc:
        raise _store_refusal("evidence_pass", exc) from None
    for row in rows:
        path = row.get("path")
        if not path or not os.path.exists(sweeper.extended_path(path)):
            reasons.append("session %s: the copy %s has no file"
                           % (session, row["id"]))
            continue
        try:
            with open(sweeper.extended_path(path), "rb") as stream:
                raw = stream.read()
        except OSError:
            reasons.append("session %s: the copy %s cannot be read"
                           % (session, row["id"]))
            continue
        if hashlib.sha256(raw).hexdigest() != row["sha256"]:
            reasons.append("session %s: the copy %s no longer hashes to its row"
                           % (session, row["id"]))
    return reasons, rows


def _custody_folders(closed, rows, recorded=()):
    """Every folder that holds a copy: each recorded one, the closed copy and rows.

    Folders are one however they are spelled: the list is deduplicated on the
    real path, so a junction and its target are scanned once.
    """
    folders, seen = [], set()

    def add(folder):
        key = os.path.normcase(_real_path(folder))
        if key not in seen:
            seen.add(key)
            folders.append(Path(folder))

    for folder in recorded or ():
        add(folder)
    for item in ([closed] if closed else []) + list(rows):
        path = item.get("path") if isinstance(item, dict) else None
        if path:
            add(Path(path).parent)
    return folders


class _OtherStores:
    """The other sessions' stores, opened read-only and only when an id asks.

    Real host logs share message ids between sessions (forks), so a custody file
    may hold an id another session's store holds too. The index is built once
    per pass — never once per session — and reading it is read-only by URI: it
    is never created and never checkpoints a writer's WAL. A pass that names no
    message opens no other store at all. A store that cannot be read is named
    beside the hint, never skipped silently.
    """
    def __init__(self, control_conn, trace_paths):
        self._control = control_conn
        self._roots = []
        for path in trace_paths:
            if not isinstance(path, (str, os.PathLike)):
                continue
            root = Path(path).parent.parent
            if os.path.normcase(str(root)) not in {
                    os.path.normcase(str(one)) for one in self._roots}:
                self._roots.append(root)
        self._loaded = False
        self._held = {}
        self._unreadable = []

    def _load(self):
        self._loaded = True
        try:
            sids = [row["sid"] for row in self._control.execute(
                "SELECT sid FROM sessions")]
        except sqlite3.Error as exc:
            raise _store_refusal("evidence_pass", exc) from None
        for sid in sids:
            path = None
            for root in self._roots:
                # r20: a twin's folder answers `isfile` for this name on a
                # case-insensitive volume; only the exact folder is this session'
                folder = exact_child(root, sid)
                if folder is None:
                    continue
                candidate = folder / "trace.db"
                if os.path.isfile(sweeper.extended_path(candidate)):
                    path = candidate
                    break
            if path is None:
                continue
            conn = None
            try:
                conn = _open_readonly(path)
                for row in conn.execute(
                        "SELECT message_id FROM owner_messages WHERE session_id=?",
                        (sid,)):
                    self._held.setdefault(row[0], set()).add(sid)
            except (sqlite3.Error, OSError):
                self._unreadable.append(sid)
            finally:
                if conn is not None:
                    conn.close()

    def owner(self, msg_id, asking):
        """The sid of another imported store that holds `msg_id`, or None."""
        if not self._loaded:
            self._load()
        for sid in sorted(self._held.get(msg_id, ())):
            if sid != asking:
                return sid
        return None

    def unreadable(self):
        if not self._loaded:
            self._load()
        return sorted(self._unreadable)


def _open_readonly(path):
    """A trace store opened read-only: never created, never checkpointed.

    A plain path is opened through SQLite's own URI; a path past MAX_PATH goes
    through its extended-length form, percent-encoded, because SQLite's URI
    reader would otherwise misread the `?` of `\\\\?\\`.
    """
    text = str(path)
    if len(os.path.abspath(text)) < 260:
        uri = Path(text).resolve().as_uri() + "?mode=ro"
    else:
        uri = "file:" + urllib.parse.quote(sweeper.extended_path(text),
                                           safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _scan_custody(session, closed, rows, stored, covered, unread, others,
                  recorded=None):
    """THE INVARIANT: every message in every file of every custody folder.

    Each file's name must be its hash (a `.tmp-` file is read without that
    rule); each file is read by this module's own reader (`half_ok`: a half last
    line counts up to its last full line). A folder that cannot be listed, a
    subfolder, a link and a file that cannot be read are named, never skipped.
    A message in a file and not in the store is named with the file to capture;
    when another imported store holds it, the hint says whose it is instead — as
    text, through the one read-only index of the pass, and the pass stays
    incomplete. A file's message without an id, and a bad record, are named when
    the closed copy does not hold them too. A stored id the closed copy does not
    hold is excused when a file holds it with that hash — by name, and it still
    needs its coverage or an unread reason.
    """
    reasons, notes = [], []
    infos = {}
    for folder in _custody_folders(closed, rows, recorded):
        state, why = _folder_state(folder)
        if state == "gone":
            # a folder really gone names nothing to read; a row whose file is
            # gone is named by _copy_rows instead
            continue
        if state == "unreadable":
            reasons.append(
                "session %s: the custody folder %s cannot be listed (%s)"
                % (session, folder, why))
            continue
        try:
            entries = sorted(os.scandir(sweeper.extended_path(folder)),
                             key=lambda one: one.name)
        except OSError as exc:
            reasons.append(
                "session %s: the custody folder %s cannot be listed (%s)"
                % (session, folder, type(exc).__name__))
            continue
        for entry in entries:
            item = folder / entry.name
            try:
                if entry.is_symlink():
                    reasons.append("session %s: %s is a link, not a file"
                                   % (session, item.name))
                    continue
                if entry.is_dir():
                    reasons.append("session %s: %s is a subfolder, not a file"
                                   % (session, item.name))
                    continue
                if not entry.is_file():
                    reasons.append("session %s: %s is not a regular file"
                                   % (session, item.name))
                    continue
            except OSError as exc:
                reasons.append("session %s: %s cannot be examined (%s)"
                               % (session, item.name, type(exc).__name__))
                continue
            try:
                info = read_log(item, final=True, half_ok=True)
            except CountRefused as exc:
                reasons.append("session %s: %s cannot be read (%s)"
                               % (session, item.name, exc.code))
                continue
            infos[Path(item)] = info
            if info.get("half_last_line"):
                notes.append("session %s: half last line dropped in %s"
                             % (session, item))
            if not item.name.startswith(".tmp-") \
                    and item.name.rsplit(".", 1)[-1] != info["sha256"]:
                reasons.append("session %s: %s is not named by its hash"
                               % (session, item.name))
    held = {}
    for path in sorted(infos):
        for msg_id, hashes in infos[path]["ids"].items():
            for digest in hashes:
                held.setdefault(str(msg_id), {}).setdefault(digest, path)
    stored_pairs = set(stored.items())
    for msg_id in sorted(held):
        hashes = held[msg_id]
        if len(hashes) > 1:
            reasons.append("session %s: %s carries more than one text across "
                           "the custody files: a person must decide"
                           % (session, msg_id))
            continue
        digest, path = next(iter(hashes.items()))
        if (msg_id, digest) not in stored_pairs:
            owner = others.owner(msg_id, session)
            if owner is not None:
                reasons.append(
                    "session %s: %s is in %s and also held by session %s; "
                    "capture that file"
                    % (session, msg_id, path, owner))
            else:
                hint = ("session %s: %s is in %s and not in the store: "
                        "capture that file" % (session, msg_id, path))
                broken = others.unreadable()
                if broken:
                    hint += "; could not be read: %s" % ", ".join(broken)
                reasons.append(hint)
    closed_info = None
    closed_path = Path(closed["path"]) if closed and closed.get("path") else None
    if closed_path is not None:
        closed_info = infos.get(closed_path)
        if closed_info is None:
            try:
                closed_info = read_log(closed_path, final=True, half_ok=True)
            except CountRefused as exc:
                reasons.append("session %s: the closed copy cannot be read (%s)"
                               % (session, exc.code))
        if closed_info is not None and closed_info["sha256"] != closed["sha256"]:
            raise CountRefused(
                "copy_changed", "evidence_pass",
                f"session {session}: {closed['path']} does not hash to the copy "
                f"closed at {closed['at']}")
    known_lines = {problem["line_hash"]
                   for problem in (closed_info or {}).get("problems", [])}
    known_without = {(missing["position"], missing["text_hash"])
                     for missing in (closed_info or {}).get("without_id", [])}
    for path in sorted(infos):
        info = infos[path]
        if closed_info is not None and path == closed_path:
            continue
        for problem in info["problems"]:
            if problem["line_hash"] not in known_lines:
                reasons.append(
                    "session %s: %s holds a record at line %s that cannot be "
                    "read (%s)" % (session, path.name, problem["position"],
                                   problem["reason"]))
        for missing in info["without_id"]:
            if (missing["position"], missing["text_hash"]) not in known_without:
                reasons.append("session %s: %s holds a message with no id at "
                               "line %s" % (session, path.name,
                                            missing["position"]))
    excused = {}
    comparison = None
    if closed_info is not None:
        base_comparison = compare(closed_info, stored)
        for msg_id in base_comparison["missing_in_log"]:
            where = (held.get(msg_id) or {}).get(stored.get(msg_id))
            if where is not None:
                excused[msg_id] = str(where)
        comparison = compare(closed_info, stored, excused)
        for msg_id, where in sorted(excused.items()):
            notes.append(
                "session %s: %s is not in the closed copy and %s holds it with "
                "that hash; it is left out of the comparison by name"
                % (session, msg_id, where))
            if msg_id not in covered and msg_id not in unread:
                reasons.append(
                    "session %s: %s is in the store and in %s but no lane input "
                    "covers it and no unread reason is given"
                    % (session, msg_id, where))
    return reasons, notes, excused, comparison


def evidence_pass(control_conn, sessions, lane_inputs=(), **unexpected):
    """The pass over every session: every custody file now, and its coverage.

    A session is COMPLETE only if every message in EVERY file of its custody
    folder is in the store and read. A `log` named by the caller — as a keyword
    or in a session entry — is ignored and reported as ignored: the files are
    always the custody folder's.
    """
    ignored = []
    reasons: list = []
    notes: list = []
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
    others = _OtherStores(
        control_conn, [item.get("trace") for item in sessions or ()
                       if isinstance(item, dict)])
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
            events, prompts = _control_prompts(control_conn, session)
            if events == 0:
                # the record says nothing about this session (not a lane the
                # governor started or woke): its own store's rows are read, and
                # the pass says so — nothing here was verified against a record
                prompts = _trace_prompts(conn, session)
                notes.append("session %s: the governor's record holds no prompt "
                             "for this session; its own store's rows are read"
                             % session)
            entry, prompts, trace_notes = _coverage_record(
                control_conn, session, conn, covered.get(session, set()),
                unread, prompts)
            stored = {row["message_id"]: row["text_hash"] for row in conn.execute(
                "SELECT message_id, text_hash FROM owner_messages")}
        except sqlite3.Error as exc:
            raise _store_refusal("evidence_pass", exc) from None
        finally:
            if own:
                conn.close()
        governor.extend(prompts)
        notes.extend(trace_notes)
        entries.append(entry)
        counts[session] = _latest_count(control_conn, session)

        closed = _newest_copy(control_conn, session)
        settlement = _settlement(control_conn, session)
        if closed is None:
            reasons.append("session %s was never closed: no close recorded a "
                           "copy" % session)
        row_reasons, rows = _copy_rows(control_conn, session)
        reasons.extend(row_reasons)
        unread_ids = {str(one["id"]) for one in entry.get("unread") or []}
        recorded = _recorded_custody_folders(control_conn, session)
        scan_reasons, scan_notes, excused, comparison = _scan_custody(
            session, closed, rows, stored, covered.get(session, set()),
            unread_ids, others, recorded)
        reasons.extend(scan_reasons)
        notes.extend(scan_notes)
        if settlement is not None and (
                closed is None or settlement["seq"] > closed["seq"]):
            reasons.append(
                "session %s: settled by %s but not closed since; close the "
                "settled log" % (session, settlement["actor"] or "(no actor)"))
        elif settlement is not None:
            notes.append(
                "session %s: the rewrite is settled by %s: %s"
                % (session, settlement["actor"] or "(no actor)",
                   settlement["payload"].get("reason") or "(no reason)"))
        elif _unsettled_rewrite(control_conn, session) is not None:
            reasons.append("session %s: a rewrite is unsettled since %s; a "
                           "person settles it"
                           % (session, _unsettled_rewrite(
                               control_conn, session)["at"]))
        if comparison is not None and closed is not None:
            entry["found_in"] = dict(excused)
            if comparison["late_notices"]:
                entry["late_notices"] = {one: stored.get(one)
                                         for one in comparison["late_notices"]}
                notes.append("session %s: %s was stored as a message before its "
                             "notice arrived; the row stays and the host's "
                             "notice is read"
                             % (session,
                                ", ".join(comparison["late_notices"])))
            specs.append({"log": closed["path"], "session": session})
            counts[session] = dict(counts[session] or {},
                                   custody_copy=closed["id"],
                                   compared_at=closed["sha256"])
            if not comparison["match"]:
                reasons.append(
                    "session %s: the store and the closed copy differ now "
                    "(in the store and not the copy=%s, in the copy and not the "
                    "store=%s, text changed=%s, double=%s, bad records=%s, "
                    "without an id=%d)"
                    % (session, comparison["missing_in_log"],
                       comparison["missing_in_store"],
                       comparison["text_changed"], comparison["double"],
                       [problem["position"] for problem in comparison["problems"]],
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
                "session %s: %d uncovered, %d not captured, %d unattributed "
                "and uncovered, %d undumped window(s), %d bad record(s)"
                % (report.session, len(report.uncovered),
                   len(report.not_captured),
                   len(report.unattributed_not_covered),
                   len(report.windows), len(report.problems)))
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
            "counts": counts, "reasons": reasons, "notes": notes,
            "ignored": sorted(set(ignored))}
