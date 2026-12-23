#!/usr/bin/env python3
"""owner_input — the LED-6 capture of user input into the session's `trace.db`.

Every user message of a host session becomes one `owner_messages` row: its id,
its time, the turn it arrived in, the **hash** of its text (never the text), the
prompt id it carries and its attribution. A message delivered in the middle of a
turn is its own row: a `prompt.steered` and a `context.append_message` are read
beside `turn.prompt`, and the empty `turn_position` of a steer is filled from the
turn it preempted (S3's measured wire: a steer ends the running turn at its next
step and opens the next one, so the turn it arrived in is the one it preempted).

**Attribution is a closed rule**, applied per distinct `(id, text hash)`:

1. the id is recorded in `governor_prompts` for **this** session, the message's
   hash is the recorded one, and this is the id's **first use** -> `governor`;
2. the id is recorded but the text differs, the id carries more than one text, or
   this is not its first use -> `unattributed` (R24: a prompt id counts once);
3. the id is in the caller's second source (`owners=`) -> `owner`;
4. otherwise -> `unattributed`, never `owner`: every lane can read the host token
   and send a user message, so nothing but a second source makes one the owner's
   (R21).

*First use* is the host's own pair of record kinds for one message — the prompt
it opened the turn with (`turn.prompt` or `prompt.steered`) and the
`context.append_message` copy — each appearing once, with one text. Any other
combination, a kind repeated included, is a second use: a lane that copies a
prompt id **and** its text produces exactly that shape, the log cannot tell the
two apart, and the answer is `unattributed`. A recorded id is never the owner's.

A user message that carries no id is **reported, never skipped**: it cannot be
stored under an invented id, so the capture stores every other message and names
it in the result (`without_id`: position in the log, time, text hash). The count
reports it as a mismatch and the evidence pass is then incomplete; refusing the
whole session would lose the rest.

The `task:` message-id prefix decides only whether a `prompt.steered` is a
person's steer or a host task notification (the host carries no origin on a
steer); it attributes nothing.

Two runs over the same log add nothing: a row whose id is stored with the same
data is skipped, and a stored id with other data refuses rather than being
rewritten. `turns` and `host_events` are keyed the same way.

`record_prompt` is the governor's moment *before* it sends: id, session, text
hash and kind, so the message that arrives later can be told by id. `mark_unread`
records a pass's reason on a message it did not read.

PARTIAL: the caller is the governor's session path (S7a); nothing in this tree
calls these yet. Python 3.10, standard library only.
"""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import interfaces as ifc
import sweeper

INTERFACE = "OwnerInput"
UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"
SOURCE = "host_log"
PROMPT_KINDS = ("prompt", "steer")
#: The host's own origins: not a person's message, so not a row at all.
HOST_ORIGINS = ("injection", "task", "cron_job", "skill_activation",
                "system_trigger")
#: Codes this module names itself (the interface vocabulary has no turn for a
#: host log); `interfaces.CODES` is used where one fits.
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


def _iso(milliseconds, fallback):
    """The log's own epoch milliseconds, in the store's one spelling."""
    if isinstance(milliseconds, bool) or not isinstance(milliseconds, (int, float)):
        return fallback
    return datetime.fromtimestamp(milliseconds / 1000.0,
                                  timezone.utc).strftime(UTC_FORMAT)


def _whole(value):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def text_hash(text):
    """One hash for one text: the spelling `owner_coverage` reads, and it must."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def text_of(parts):
    """The text of a content list: the parts' `text` fields, joined."""
    out = []
    for part in parts or ():
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            out.append(part["text"])
    return "".join(out)


def _reparse_component(path):
    for item in [path] + list(path.parents):
        if sweeper.is_reparse_point(item):
            return item
    return None


def _raw_records(path, call="capture"):
    """Every JSON object of the log with its 1-based position, or a refusal.

    Nothing is skipped silently: a line that is not an object, a broken last
    line and an unreadable file each refuse with their line number.
    """
    path = Path(path)
    if not path.exists():
        raise CaptureRefused("log_missing", call, str(path))
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        raise CaptureRefused("log_refused", call,
                             f"{component} is a reparse point and is not followed")
    try:
        if path.stat().st_size == 0:
            raise CaptureRefused("log_empty", call, str(path))
        body = path.read_text(encoding="utf-8-sig")
    except PermissionError:
        raise CaptureRefused("log_locked", call, str(path)) from None
    except CaptureRefused:
        raise
    except (OSError, UnicodeError) as exc:
        raise CaptureRefused("log_unreadable", call,
                             f"{path}: {type(exc).__name__}") from None
    lines = body.splitlines(keepends=True)
    last = len(lines) - 1
    records = []
    for number, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if number == last and not line.endswith("\n"):
                raise CaptureRefused("log_truncated", call,
                                     f"{path}[{number + 1}]: a half last line") \
                    from None
            raise CaptureRefused("log_unreadable", call,
                                 f"{path}[{number + 1}]: not JSON") from None
        if not isinstance(record, dict):
            raise CaptureRefused("log_unreadable", call,
                                 f"{path}[{number + 1}]: a line that is not "
                                 f"an object") from None
        records.append((number + 1, record))
    if not records:
        raise CaptureRefused("log_empty", call, str(path))
    return records


def _message_id(record):
    kind = record.get("type")
    if kind == "turn.prompt":
        return record.get("promptId")
    if kind == "prompt.steered":
        return record.get("messageId") or next(
            iter(record.get("promptIds") or []), None)
    if kind == "context.append_message":
        message = record.get("message")
        return message.get("id") if isinstance(message, dict) else None
    return None


def _message_records(records):
    """Every user message of the log, one dict per occurrence, in log order.

    `records` is `(position, record)` as `_raw_records` returns it; `position` is
    kept so a message that carries no id can be named by its place in the log.
    A test replaces this function to simulate a capture whose parser misses a
    message: the independent count must then report the id as missing.
    """
    out = []
    turn = None
    for position, record in records:
        kind = record.get("type")
        if kind == "turn.prompt":
            value = _whole(record.get("turnId"))
            if value is not None:
                turn = value
            origin = (record.get("origin") or {}).get("kind")
            if origin in HOST_ORIGINS:
                continue
            msg_id = record.get("promptId")
            text = text_of(record.get("input"))
        elif kind == "prompt.steered":
            msg_id = record.get("messageId") or next(
                iter(record.get("promptIds") or []), None)
            if isinstance(msg_id, str) and msg_id.startswith("task:"):
                continue          # a background-task notice, not a steer
            text = text_of(record.get("content"))
        elif kind == "context.append_message":
            message = record.get("message")
            if not isinstance(message, dict):
                raise CaptureRefused("log_unreadable", "capture",
                                     "an append_message carries no message")
            origin = (message.get("origin") or {}).get("kind")
            if message.get("role") != "user":
                continue
            if origin in HOST_ORIGINS:
                continue          # the host's own text is not a person's
            msg_id = message.get("id")
            text = text_of(message.get("content"))
        else:
            continue
        out.append({"id": msg_id, "hash": text_hash(text),
                    "at_ms": record.get("time"), "turn": turn,
                    "kind": kind, "position": position})
    return out


#: The host's own two record kinds for one message: the prompt it opened the turn
#: with, and the copy it appends to the context (the replay corpus shows both).
PROMPT_KINDS_RECORD = ("turn.prompt", "prompt.steered")
APPEND_KIND = "context.append_message"


def _first_use(kinds):
    """True only for the host's prompt+append pair of one message (R24).

    One prompt entry and at most one appended copy, nothing else: any other
    combination — a kind repeated included — is a second use. A lane that copies
    a prompt id and its text produces exactly that shape, and since the log
    cannot tell the two apart the message is unattributed rather than claimed.
    """
    prompts = [kind for kind in kinds if kind in PROMPT_KINDS_RECORD]
    appends = [kind for kind in kinds if kind == APPEND_KIND]
    return (len(prompts) == 1 and len(appends) <= 1
            and len(prompts) + len(appends) == len(kinds))


def _attribution(msg_id, digest, hashes, kinds, recorded, owners):
    """The closed rule of the module docstring, in that order."""
    if len(hashes) > 1:
        return "unattributed"
    if msg_id in recorded:
        if recorded[msg_id] != digest or not _first_use(kinds):
            return "unattributed"
        return "governor"
    if msg_id in owners:
        return "owner"
    return "unattributed"


def _write_turns(conn, session, records, stamp):
    changed = 0
    for _, record in records:
        kind = record.get("type")
        if kind == "turn.prompt":
            turn = _whole(record.get("turnId"))
            if turn is None:
                continue
            turn_id = str(turn)
            if conn.execute("SELECT 1 FROM turns WHERE turn_id=?",
                            (turn_id,)).fetchone() is None:
                conn.execute(
                    "INSERT INTO turns(turn_id, session_id, agent_id, opened_at, "
                    "outcome) VALUES(?, ?, ?, ?, 'open')",
                    (turn_id, session, record.get("agentId"),
                     _iso(record.get("time"), stamp)))
                changed += 1
        elif kind == "turn.ended":
            turn = _whole(record.get("turnId"))
            if turn is None:
                continue
            turn_id = str(turn)
            outcome = {"completed": "completed", "cancelled": "cancelled",
                       "failed": "failed"}.get(record.get("reason"), "unknown")
            closed = _iso(record.get("time"), stamp)
            steps = _whole(record.get("steps"))
            if conn.execute("SELECT 1 FROM turns WHERE turn_id=?",
                            (turn_id,)).fetchone() is None:
                conn.execute(
                    "INSERT INTO turns(turn_id, session_id, agent_id, opened_at, "
                    "closed_at, outcome, steps) VALUES(?, ?, ?, NULL, ?, ?, ?)",
                    (turn_id, session, record.get("agentId"), closed, outcome,
                     steps))
                changed += 1
            else:
                changed += conn.execute(
                    "UPDATE turns SET closed_at=?, outcome=?, steps=? "
                    "WHERE turn_id=? AND closed_at IS NULL",
                    (closed, outcome, steps, turn_id)).rowcount
    return changed


def _write_events(conn, records, stamp):
    kinds = {"turn.prompt": "message", "prompt.steered": "steer",
             "context.append_message": "message", "turn.ended": "turn",
             "turn.cancel": "cancel"}
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM host_events"
                       ).fetchone()[0]
    for _, record in records:
        kind = kinds.get(record.get("type"))
        if kind is None:
            continue
        payload = hashlib.sha256(
            json.dumps(record, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True).encode("utf-8")).hexdigest()
        message_id = _message_id(record)
        ref = None if record.get("turnId") is None else str(record.get("turnId"))
        found = conn.execute(
            "SELECT 1 FROM host_events WHERE kind=? AND ifnull(message_id, '')=? "
            "AND payload_hash=? AND ifnull(ref, '')=?",
            (kind, message_id or "", payload, ref or "")).fetchone()
        if found is not None:
            continue
        seq += 1
        conn.execute(
            "INSERT INTO host_events(seq, at, kind, message_id, payload_hash, ref) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (seq, _iso(record.get("time"), stamp), kind, message_id, payload, ref))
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


def capture(conn, session_id, log_path, *, owners=(), at=None):
    """Read the log and write `owner_messages`, `turns` and `host_events`."""
    session = _text(session_id, "capture", "session_id")
    stamp = _now(at)
    second_source = set()
    for one in owners or ():
        second_source.add(_text(one, "capture", "an owner message id"))
    records = _raw_records(log_path)
    try:
        recorded = {row["prompt_id"]: row["text_hash"] for row in conn.execute(
            "SELECT prompt_id, text_hash FROM governor_prompts "
            "WHERE session_id=?", (session,))}
    except sqlite3.Error as exc:
        raise _store_refusal("capture", exc) from None

    order, grouped, anonymous = [], {}, []
    for item in _message_records(records):
        if not item["id"]:
            # Never a refusal: a message with no id cannot be stored under one,
            # but the session's other messages must still be captured. It is
            # named here, the count reports it and the pass is incomplete.
            anonymous.append({"position": item["position"],
                              "at": _iso(item["at_ms"], stamp),
                              "text_hash": item["hash"]})
            continue
        if item["id"] not in grouped:
            grouped[item["id"]] = {"first": item, "hashes": set(), "kinds": []}
            order.append(item["id"])
        grouped[item["id"]]["hashes"].add(item["hash"])
        grouped[item["id"]]["kinds"].append(item["kind"])

    added, skipped = [], []
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for msg_id in order:
                entry = grouped[msg_id]
                item = entry["first"]
                prompt_id = msg_id if msg_id in recorded else None
                who = _attribution(msg_id, item["hash"], entry["hashes"],
                                   entry["kinds"], recorded, second_source)
                row = conn.execute(
                    "SELECT * FROM owner_messages WHERE message_id=?",
                    (msg_id,)).fetchone()
                if row is not None:
                    same = (row["session_id"] == session
                            and row["text_hash"] == item["hash"]
                            and row["at"] == _iso(item["at_ms"], stamp)
                            and row["turn_position"] == item["turn"]
                            and row["attribution"] == who
                            and (row["prompt_id"] or None) == prompt_id)
                    if not same:
                        raise CaptureRefused(
                            ifc.REQUEST_ID_REUSED, "capture",
                            f"{msg_id} is stored with other data; the capture "
                            f"never rewrites a message")
                    skipped.append(msg_id)
                    continue
                conn.execute(
                    "INSERT INTO owner_messages(message_id, session_id, at, "
                    "turn_position, text_hash, prompt_id, attribution, lane, "
                    "source, unread_reason) VALUES(?, ?, ?, ?, ?, ?, ?, NULL, ?, "
                    "NULL)",
                    (msg_id, session, _iso(item["at_ms"], stamp), item["turn"],
                     item["hash"], prompt_id, who, SOURCE))
                added.append(msg_id)
            turns = _write_turns(conn, session, records, stamp)
            _write_events(conn, records, stamp)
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
            "messages": len(order), "turns": turns,
            "without_id": anonymous,
            "events": conn.execute("SELECT COUNT(*) FROM host_events"
                                   ).fetchone()[0],
            "governor": attribution.get("governor", 0),
            "owner": attribution.get("owner", 0),
            "unattributed": attribution.get("unattributed", 0)}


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
