#!/usr/bin/env python3
"""owner_input — the LED-6 capture of user input into the session's `trace.db`.

Every user message of a host session becomes one `owner_messages` row: its id,
its time, the turn it arrived in, the **identity hash** of its content (never the
text), the prompt id it carries and its attribution. The log is read by
`core/host_log.py` — the one reader, with the host's own record shapes as a table
of data (facts F1..F7 there) — so this module keeps no parsing of its own. A
`task:` steer whose notice is not in the log yet is `pending_notice` while the
log grows (nothing is stored; the pass says so) and a message once the log is
final.

**One record never stops the session.** A record the reader cannot place is named
in the result (`problems`: position, type, reason, the hash of its line — never
its text) and the walk goes on: every other message is stored, the count reports
the same records and the pass is incomplete. The session is refused only when the
**file** cannot be trusted (missing, locked, not UTF-8, a middle line that is no
JSON, a half last line, empty). A stored id whose text changed in the log is
named `text_changed`, and the stored row keeps the text it was given.

**Attribution** is a closed rule, per id:

1. the id is recorded in `governor_prompts` for **this** session, the record's
   `at` is not later than the message (whole seconds), the identity is the
   recorded text, and this is the id's first use -> `governor`;
2. otherwise, when the id is recorded, -> `unattributed` (R24: a prompt id counts
   once);
3. the id is in the caller's second source (`owners=`) -> `owner`;
4. otherwise -> `unattributed`, never `owner` (R21).

*First use* is one of each of the host's record kinds for one id and hash — one
`turn.prompt`, one `prompt.steered` and one `context.append_message`, in any
order: that is one message. A second record of the same kind is a second use, and
because a lane copying an id **and** its text produces exactly that shape the
answer is `unattributed`. The rule lives once, in `host_log.first_use`, and the
coverage calls the same one.

**A late notice keeps its row.** A `task:` steer the close stored as a message,
whose notice (same id, same hash) arrives after a resume, is still a row; the
capture writes an event saying so and the count and pass leave it out by name.
Other text is never excused.

**A shared id.** Real host logs share message ids between sessions — a fork
starts with the parent's messages. A mid-session capture stores what **its own**
log holds, whatever another session's store holds. At the close (`fresh`) the
store's rows are thrown away and rebuilt from this session's log and the
governor's record: a row of any session for an id this log carries is discarded
and named, never compared and never an obstacle.

**A repeat** compares a stored row on **session and hash**. The attribution may
move only `unattributed -> owner` and `governor -> unattributed`, each with a
`host_events` row whose `ref` names the reason; towards `governor` only when the
caller hands the governor's own record (`proven`), never on the store's word — a
capture run mid-session stored the prompt as someone else's, and the close's
record proves it. A record
without a time keeps the stored one. The prompts, stored rows and event keys are
read inside the `BEGIN IMMEDIATE` unit, once per capture.

`record_prompt` is the governor's moment *before* it sends; it refuses a time
without a zone (its callers give UTC, written so) and stores one zoned spelling.
`sync_prompts` makes the trace's rows an output of that record at the close: a
row the record does not name is foreign and removed, and a row that contradicts
it is overwritten — both named, and neither refuses the close.
`mark_unread` records a pass's reason on a message it did not read. PARTIAL: the
caller is S7a.
Python 3.10, standard library only.
"""
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone

import host_log
import interfaces as ifc

INTERFACE = "OwnerInput"
UTC_FORMAT = "%Y-%m-%dT%H:%M:%S"
UTC_ZONE_FORMAT = "%Y-%m-%dT%H:%M:%S+00:00"
SOURCE = "host_log"
PROMPT_KINDS = ("prompt", "steer")
#: A text hash is a SHA-256 hexdigest, lowercase: the spelling `text_hash` writes.
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
#: Codes this module names itself (the log's own codes come from host_log).
REFUSALS = ()


class CaptureRefused(RuntimeError):
    """A named refusal: a code, the call, and a detail a caller can act on."""

    def __init__(self, code, call=None, detail=None):
        if code not in ifc.CODES and code not in host_log.REFUSALS:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.code = code
        self.call = call
        self.detail = detail
        super().__init__(f"{INTERFACE} refused: {code}"
                         + (f" ({call})" if call else "")
                         + (f": {detail}" if detail else ""))


def _store_refusal(call, error):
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


def _now(at=None, call="capture"):
    if at is None:
        return datetime.now(timezone.utc).strftime(host_log.UTC_ZONE_FORMAT)
    return _at_stamp(at, call)


def _at_stamp(value, call):
    """One spelling for one readable zoned time; anything else refuses.

    A time without a zone is refused: its callers give UTC, written so. A stored
    time without a zone attributes nothing.
    """
    parsed = host_log.parse_time(value)
    if parsed is None:
        raise CaptureRefused(
            ifc.REQUEST_INVALID, call,
            f"the time cannot be read or carries no zone; write "
            f"{host_log.UTC_ZONE_FORMAT}")
    return parsed.strftime(host_log.UTC_ZONE_FORMAT)


def _seconds(milliseconds):
    return None if milliseconds is None else int(milliseconds // 1000)


def _iso(milliseconds, fallback):
    if milliseconds is None:
        return fallback
    return datetime.fromtimestamp(_seconds(milliseconds),
                                  timezone.utc).strftime(
                                      host_log.UTC_ZONE_FORMAT)


def text_hash(text):
    """One hash for one text: the spelling the governor records."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _digest(value, call, name="digest"):
    """A text hash that has the form of one: a lowercase SHA-256 hexdigest."""
    text = _text(value, call, name)
    if not DIGEST.match(text):
        raise CaptureRefused(ifc.REQUEST_INVALID, call,
                             f"the {name} is not a SHA-256 hexdigest (64 "
                             f"lowercase hex): {text[:40]!r}")
    return text


def _parse_at(value):
    """The whole seconds of a stored zoned time, or None."""
    parsed = host_log.parse_time(value)
    if parsed is None:
        return None
    try:
        return int(parsed.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _first_use(kinds):
    """One of each of the host's kinds for one id and hash is one use (R5)."""
    return host_log.first_use(kinds)


def _attribution(msg_id, digest, hashes, kinds, first_time_only, recorded,
                 owners, at_seconds):
    """`(attribution, reason)` — the closed rule of the module docstring."""
    if len(hashes) > 1:
        return "unattributed", "two-texts"
    if msg_id in recorded:
        recorded_hash, recorded_at, readable = recorded[msg_id]
        if not readable:
            return "unattributed", "time-unreadable"
        if at_seconds is None:
            return "unattributed", "no-time"
        if recorded_at is not None and recorded_at > at_seconds:
            return "unattributed", "recorded-later"
        if recorded_hash != digest:
            return "unattributed", "other-text"
        if not _first_use(kinds):
            return "unattributed", "not-first-use"
        return "governor", None
    if msg_id in owners:
        return "owner", None
    return "unattributed", "no-recorded-id" if first_time_only else None


def _move(stored, computed, proven=False):
    """A repeat may move a row only these ways; towards governor only on proof.

    `proven` says the prompts are the governor's own record (`control.db`), not
    the trace's rows: then a later capture may correct `unattributed ->
    governor`, which is what a capture run mid-session needs when the close's
    record proves the message (R20). Without the record the move stays refused.
    """
    if computed == stored:
        return stored
    if stored == "unattributed" and computed == "owner":
        return "owner"
    if stored == "unattributed" and computed == "governor" and proven:
        return "governor"
    if stored == "governor" and computed == "unattributed":
        return "unattributed"
    return stored


def _write_turns(conn, session, turns, stamp, problems):
    changed = 0
    known = {row[0] for row in conn.execute("SELECT turn_id FROM turns")}
    for turn in turns:
        try:
            turn_id = turn["turn_id"]
            opened = None if turn["opened_at"] is None \
                else _iso(turn["opened_at"], stamp)
            closed = None if turn["closed_at"] is None \
                else _iso(turn["closed_at"], stamp)
            if turn_id not in known:
                conn.execute(
                    "INSERT INTO turns(turn_id, session_id, agent_id, opened_at, "
                    "closed_at, outcome, steps) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (turn_id, session, turn["agent_id"], opened, closed,
                     turn["outcome"], turn["steps"]))
                known.add(turn_id)
                changed += 1
                continue
            if closed is None and turn["outcome"] is None:
                continue
            changed += conn.execute(
                "UPDATE turns SET closed_at=?, outcome=?, steps=? "
                "WHERE turn_id=? AND closed_at IS NULL",
                (closed, turn["outcome"], turn["steps"], turn_id)).rowcount
        except sqlite3.Error:
            raise
        except Exception as exc:
            problems.append(_problem(turn, exc))
    return changed


def _problem(item, exc):
    """One record's problem: position, type, reason, the hash of its line."""
    return {"position": item.get("position"), "type": str(item.get("type")),
            "reason": getattr(exc, "reason", None)
            or "unreadable-" + type(exc).__name__.lower(),
            "line_hash": item.get("line_hash", "")}


def _event_key(kind, message_id, payload, ref):
    return (kind, message_id or "", payload, ref or "")


def _write_event(conn, known, seq, record, kind, message_id, ref, stamp):
    payload = hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False, default=str).encode(
                       "utf-8", "surrogatepass")).hexdigest()
    key = _event_key(kind, message_id, payload, ref)
    if key in known:
        return seq
    try:
        at = host_log.time_of(record)
    except Exception:
        at = None
    seq += 1
    conn.execute(
        "INSERT INTO host_events(seq, at, kind, message_id, payload_hash, ref) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (seq, _iso(at, stamp), kind, message_id, payload, ref))
    known.add(key)
    return seq


def _write_events(conn, records, stamp, known, seq, problems):
    kinds = {"turn.prompt": "message", "prompt.steered": "steer",
             "context.append_message": "message", "turn.steer": "steer",
             "turn.ended": "turn", "turn.cancel": "cancel"}
    for position, record, line_hash in records:
        if record is None:
            continue
        item = {"position": position, "type": record.get("type"),
                "line_hash": line_hash}
        try:
            kind = kinds.get(record.get("type")) \
                if isinstance(record.get("type"), str) else None
            if kind is None:
                continue
            ids = host_log.ids_of(record)
            message_id = ids[0] if ids else None
            if message_id is not None and not host_log.storable_text(message_id):
                raise ValueError("an id the store cannot hold")
            ref = None if record.get("turnId") is None \
                else str(record.get("turnId"))
            seq = _write_event(conn, known, seq, record, kind, message_id, ref,
                               stamp)
        except sqlite3.Error:
            raise
        except Exception as exc:
            problems.append(_problem(item, exc))
    return seq


def _rollback(conn):
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def record_prompt(conn, prompt_id, session_id, text, kind, *, at=None,
                  digest=None):
    """The governor's record of a prompt or steer it is about to send.

    `digest` states the prompt's own text hash for a caller that holds it and not
    the text — the session's close reads it from the governor's record, where
    the message's identity **is** this hash for a text-only prompt. One of the
    two must be given; both never. A `digest` that is not a lowercase SHA-256
    hexdigest is refused: a text hash has the form of one (R24).
    """
    prompt = _text(prompt_id, "record_prompt", "prompt_id")
    session = _text(session_id, "record_prompt", "session_id")
    if kind not in PROMPT_KINDS:
        raise CaptureRefused(ifc.REQUEST_INVALID, "record_prompt",
                             f"kind is one of {PROMPT_KINDS}")
    if digest is not None and text is not None:
        raise CaptureRefused(ifc.REQUEST_INVALID, "record_prompt",
                             "a prompt is named by its text or by its digest, "
                             "not both")
    digest = _digest(digest, "record_prompt") if digest is not None \
        else text_hash(_text(text, "record_prompt", "text"))
    stamp = _now(at, "record_prompt")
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


def sync_prompts(conn, session_id, prompts):
    """The governor's record makes the trace's prompt rows its output (LED-6).

    `prompts` is the governor's own record for one session — one entry per
    prompt id, `{prompt_id, text_hash, at, kind}` — read from `control.db` and
    never from the store this writes. A row of this session that the record does
    not name is **foreign** and removed; a row whose text, session or kind
    differs from the record's is **overwritten** with it. Both are named in the
    answer and neither raises: the session's own store never blocks its close
    (R20/R24).
    """
    session = _text(session_id, "sync_prompts", "session_id")
    wanted = {}
    for one in prompts or ():
        if not isinstance(one, dict):
            raise CaptureRefused(ifc.REQUEST_INVALID, "sync_prompts",
                                 "a prompt row is an object")
        prompt = _text(one.get("prompt_id"), "sync_prompts", "prompt_id")
        kind = one.get("kind")
        if kind not in PROMPT_KINDS:
            raise CaptureRefused(ifc.REQUEST_INVALID, "sync_prompts",
                                 f"kind is one of {PROMPT_KINDS}")
        wanted[prompt] = {"prompt_id": prompt,
                          "session_id": session,
                          "at": _at_stamp(one.get("at"), "sync_prompts"),
                          "text_hash": _digest(one.get("text_hash"),
                                               "sync_prompts", "text_hash"),
                          "kind": kind}
    written, overwritten, foreign = [], [], []
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {row["prompt_id"]: dict(row) for row in conn.execute(
                "SELECT prompt_id, session_id, at, text_hash, kind FROM "
                "governor_prompts")}
            foreign = sorted(prompt for prompt, row in existing.items()
                             if row["session_id"] == session
                             and prompt not in wanted)
            for prompt in foreign:
                conn.execute("DELETE FROM governor_prompts WHERE prompt_id=?",
                             (prompt,))
                existing.pop(prompt, None)
            for prompt, row in wanted.items():
                old = existing.get(prompt)
                if old is None:
                    conn.execute(
                        "INSERT INTO governor_prompts(prompt_id, session_id, "
                        "at, text_hash, kind) VALUES(?, ?, ?, ?, ?)",
                        (prompt, session, row["at"], row["text_hash"],
                         row["kind"]))
                    written.append(prompt)
                elif (old["session_id"] != session
                      or old["text_hash"] != row["text_hash"]
                      or old["kind"] != row["kind"]
                      or old["at"] != row["at"]):
                    conn.execute(
                        "UPDATE governor_prompts SET session_id=?, at=?, "
                        "text_hash=?, kind=? WHERE prompt_id=?",
                        (session, row["at"], row["text_hash"], row["kind"],
                         prompt))
                    overwritten.append(prompt)
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise
    except sqlite3.Error as exc:
        raise _store_refusal("sync_prompts", exc) from None
    return {"written": sorted(written), "overwritten": sorted(overwritten),
            "foreign": foreign}


def _stored_events(conn):
    return {(row["kind"], row["message_id"] or "", row["payload_hash"],
             row["ref"] or "") for row in
            conn.execute("SELECT kind, message_id, payload_hash, ref FROM "
                         "host_events")}


def _discard_rows(conn, session, ids, notices):
    """The close throws the store's rows away: they are an output, not an input.

    Every row of this session, and every row of any session whose id this log
    carries, is deleted and named; a `task:` row the log's own notice certifies
    (its id **and** hash) stays, because the log says the message is real. What
    was here is never compared and never an obstacle (LED-6 R9).
    """
    discarded, kept = [], {}
    for message_id, row in sorted(_stored_rows(conn).items()):
        if (row["session_id"] == session
                and message_id.startswith("task:")
                and (message_id, row["text_hash"]) in notices):
            kept[message_id] = row
            continue
        if row["session_id"] == session or message_id in ids:
            conn.execute("DELETE FROM owner_messages WHERE message_id=?",
                         (message_id,))
            discarded.append(message_id)
    return sorted(discarded), kept


def _stored_prompts(conn, session):
    out = {}
    for row in conn.execute("SELECT prompt_id, text_hash, at FROM governor_prompts "
                            "WHERE session_id=?", (session,)):
        seconds = _parse_at(row["at"])
        out[row["prompt_id"]] = (row["text_hash"], seconds, seconds is not None)
    return out


def _proven_prompts(proven):
    """The governor's own record as `_stored_prompts`' shape: hash, seconds, readable."""
    out = {}
    for prompt_id, one in (proven or {}).items():
        if not isinstance(one, dict):
            continue
        at = one.get("at")
        seconds = _parse_at(at) if isinstance(at, str) and at else None
        out[str(prompt_id)] = (one.get("text_sha256"), seconds,
                               seconds is not None)
    return out


def capture(conn, session_id, log_path, *, owners=(), at=None, final=False,
            proven=None, fresh=False):
    """Read the log and write `owner_messages`, `turns` and `host_events`.

    `proven` is the governor's own record for the session (its `control.db`
    prompt events, `{prompt_id: {text_sha256, at}}`). A caller that holds it
    passes it, and attribution asks it and not the trace's rows: what a prompt
    was is the record's, and a later capture may correct an `unattributed` row to
    `governor` on that proof (R20).

    `fresh` is the close's own call: the store's rows are thrown away and named
    (`discarded`) before the log is walked, so the rows the close leaves are
    built from this log and the record — an attribution, an unread reason or a
    session id the store already held is never an input (R9).
    """
    session = _text(session_id, "capture", "session_id")
    stamp = _now(at)
    second_source = set()
    for one in owners or ():
        second_source.add(_text(one, "capture", "an owner message id"))
    try:
        log = host_log.read(log_path, final=final, half_ok=True)
    except host_log.LogRefused as exc:
        raise CaptureRefused(exc.code, "capture", exc.detail) from None

    order, grouped, anonymous = [], {}, []
    for message in log.messages:
        if not message.ids:
            anonymous.append({"position": message.position,
                              "at": _iso(message.at_ms, stamp),
                              "text_hash": message.hash})
            continue
        for msg_id in message.ids:
            if msg_id not in grouped:
                grouped[msg_id] = {"first": message, "hashes": set(),
                                   "kinds": [], "positions": []}
                order.append(msg_id)
            grouped[msg_id]["hashes"].add(message.hash)
            grouped[msg_id]["kinds"].append(message.kind)
            grouped[msg_id]["positions"].append(message.position)

    added, skipped, moved = [], [], []
    problems = list(log.problems)
    if log.half_last_line:
        problems.append({"position": len(log.records) + 1, "type": "",
                         "reason": "half-last-line",
                         "line_hash": log.half_last_line})
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            recorded = _stored_prompts(conn, session) if proven is None \
                else _proven_prompts(proven)
            if fresh:
                discarded, stored = _discard_rows(conn, session, grouped,
                                                  log.notices)
            else:
                discarded, stored = [], _stored_rows(conn)
            known_events = _stored_events(conn)
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM host_events"
                               ).fetchone()[0]
            for msg_id in order:
                entry = grouped[msg_id]
                item = entry["first"]
                prompt_id = msg_id if msg_id in recorded else None
                who, reason = _attribution(
                    msg_id, item.hash, entry["hashes"], entry["kinds"],
                    msg_id not in stored, recorded, second_source,
                    _seconds(item.at_ms))
                try:
                    if not host_log.storable_text(msg_id):
                        raise ValueError("an id the store cannot hold")
                    row = stored.get(msg_id)
                    if row is not None:
                        if row["session_id"] != session:
                            raise CaptureRefused(
                                ifc.REQUEST_ID_REUSED, "capture",
                                f"{msg_id} is stored for another session "
                                f"({row['session_id']}); an id belongs to one "
                                f"session")
                        if row["text_hash"] != item.hash:
                            problems.append({"position": item.position,
                                             "type": item.kind,
                                             "reason": "text-changed",
                                             "line_hash": item.line_hash})
                        moved_from = row["attribution"]
                        final_who = _move(moved_from, who,
                                          proven is not None)
                        if final_who != moved_from:
                            conn.execute(
                                "UPDATE owner_messages SET attribution=? "
                                "WHERE message_id=?", (final_who, msg_id))
                            moved.append({"message_id": msg_id,
                                          "from": moved_from, "to": final_who,
                                          "reason": reason})
                            seq = _write_event(
                                conn, known_events, seq,
                                {"type": "attribution", "time": item.at_ms},
                                "message", msg_id,
                                "attribution:%s->%s:%s"
                                % (moved_from, final_who,
                                   reason or "second-source"), stamp)
                            row["attribution"] = final_who
                        if item.at_ms is not None and row["at"] != _iso(
                                item.at_ms, stamp):
                            conn.execute(
                                "UPDATE owner_messages SET at=? "
                                "WHERE message_id=?",
                                (_iso(item.at_ms, stamp), msg_id))
                        skipped.append(msg_id)
                        continue
                    conn.execute(
                        "INSERT INTO owner_messages(message_id, session_id, at, "
                        "turn_position, text_hash, prompt_id, attribution, lane, "
                        "source, unread_reason) VALUES(?, ?, ?, ?, ?, ?, ?, NULL, "
                        "?, NULL)",
                        (msg_id, session, _iso(item.at_ms, stamp), item.turn,
                         item.hash, prompt_id, who, SOURCE))
                    stored[msg_id] = {"message_id": msg_id,
                                      "session_id": session,
                                      "at": _iso(item.at_ms, stamp),
                                      "text_hash": item.hash,
                                      "prompt_id": prompt_id,
                                      "attribution": who}
                    added.append(msg_id)
                except sqlite3.Error:
                    raise
                except CaptureRefused:
                    raise
                except Exception as exc:
                    problems.append({"position": item.position,
                                     "type": str(item.kind),
                                     "reason": getattr(exc, "reason", None)
                                     or "unreadable-"
                                     + type(exc).__name__.lower(),
                                     "line_hash": item.line_hash})
            late = [msg_id for msg_id, row in sorted(stored.items())
                    if msg_id not in grouped and msg_id.startswith("task:")
                    and (msg_id, row["text_hash"]) in log.notices]
            for msg_id in late:
                seq = _write_event(
                    conn, known_events, seq,
                    {"type": "late_notice", "message_id": msg_id,
                     "text_hash": stored[msg_id]["text_hash"]},
                    "message", msg_id, "notice-after-close", stamp)
            turns = _write_turns(conn, session, log.turns, stamp, problems)
            _write_events(conn, log.records, stamp, known_events, seq, problems)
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
            "discarded": discarded,
            "without_id": anonymous, "host_activation": log.activations,
            "problems": problems, "late_notices": late,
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
