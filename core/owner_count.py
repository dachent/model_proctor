#!/usr/bin/env python3
"""owner_count — the independent count, the custody copy and the evidence pass.

**Why a second reader.** A count taken by the capture's own parser cannot show a
mistake in it: both sides would be wrong in the same way. So this module imports
nothing from `owner_input`; it reads the host log itself, counts the raw user-role
entries and collects their ids, and the comparison is **by id** — an id in the
log and not in the store, an id in the store and not in the log, an id the log
carries with two texts. `records` and `distinct` are reported beside them so a
total can never hide a duplicate. A capture that drops a mid-turn message shows
up here as `missing_in_store`.

**Custody (R9).** The host log and `trace.db` are both agent-written, so at
session end the governor copies the log into custody, hashes the bytes it wrote,
records `host_log_copies`, and the count runs on **that copy**. Five ways of
losing the log each have a name, and none is read as "0 messages": a missing log,
a locked log, a log that changes while it is copied, a log shorter than this
session's last copy, and a half last line. An empty log refuses too: an empty
input is not a session with no owner messages. The `session_counts` row reads its
three counts as **rows attributed to** the owner, the governor and neither, so
their sum is the store's count and the number the oracle is compared with;
`mismatch` is 1 when the by-id comparison fails. S7a reads it that way.

**The pass (R8).** `evidence_pass` builds one `owner_coverage` record per session
— `captured_ids` from `owner_messages`, `covered_ids` from the lane inputs,
`unread` from the store's reasons and the caller's — and calls
`owner_coverage.check_all` rather than rebuilding that check. It is COMPLETE only
when every session's coverage is complete **and** that session has a count whose
id sets matched; a session with no count is unfinished, never zero. What is not
complete is reported with its ids, its not-captured list and its undumped
windows. `owner_coverage`'s own `complete` is the R21 attribution verdict (a user
message with no recorded prompt id is nobody's without a second source); it is
reported beside the pass and is not what makes a pass complete.

PARTIAL: the caller is the governor at session end and the evidence pass (S7a,
S11-inc). Python 3.10, standard library only.
"""
import hashlib
import json
import os
import sqlite3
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
#: Codes this module names itself; `interfaces.CODES` is used where one fits.
REFUSALS = ("log_missing", "log_empty", "log_unreadable", "log_truncated",
            "log_locked", "log_refused", "log_changed_during_copy",
            "log_shrank", "custody_copy_exists", "custody_unwritable")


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


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _text_of(parts):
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


def _stat_of(path, call="read_log"):
    try:
        info = Path(path).stat()
    except PermissionError:
        raise CountRefused("log_locked", call, str(path)) from None
    except OSError as exc:
        raise CountRefused("log_unreadable", call,
                           f"{path}: {type(exc).__name__}") from None
    return (info.st_size, info.st_mtime_ns)


def _checked_path(path, call="read_log"):
    path = Path(path)
    if not path.exists():
        raise CountRefused("log_missing", call, str(path))
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        raise CountRefused("log_refused", call,
                           f"{component} is a reparse point and is not followed")
    return path


def _user_messages(record):
    """The user-role entries of one log record, as (id, text) pairs.

    Read independently of the capture: `turn.prompt` of a person's origin, a
    `prompt.steered` that is not a `task:` notice, and a `context.append_message`
    whose role and origin are the person's.
    """
    kind = record.get("type")
    if kind == "turn.prompt":
        origin = (record.get("origin") or {}).get("kind")
        if origin in HOST_ORIGINS:
            return []
        return [(record.get("promptId"), _text_of(record.get("input")))]
    if kind == "prompt.steered":
        msg_id = record.get("messageId") or next(
            iter(record.get("promptIds") or []), None)
        if isinstance(msg_id, str) and msg_id.startswith("task:"):
            return []
        return [(msg_id, _text_of(record.get("content")))]
    if kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            return []
        origin = (message.get("origin") or {}).get("kind")
        if message.get("role") != "user":
            return []
        if origin in HOST_ORIGINS:
            return []
        return [(message.get("id"), _text_of(message.get("content")))]
    return []


def read_log(path):
    """The raw user-role count of one log, and the ids it carries.

    By id, never by total: `ids` maps each id to the text hashes the log gives
    it, `doubles` names the ids that carry more than one text, and `without_id`
    counts user-role entries that carry no id at all (they cannot be reconciled,
    so they make `compare` a mismatch rather than a zero).
    """
    path = _checked_path(path)
    try:
        size = path.stat().st_size
    except PermissionError:
        raise CountRefused("log_locked", "read_log", str(path)) from None
    except OSError as exc:
        raise CountRefused("log_unreadable", "read_log",
                           f"{path}: {type(exc).__name__}") from None
    if size == 0:
        raise CountRefused("log_empty", "read_log", str(path))
    try:
        raw = path.read_bytes()
    except PermissionError:
        raise CountRefused("log_locked", "read_log", str(path)) from None
    except OSError as exc:
        raise CountRefused("log_unreadable", "read_log",
                           f"{path}: {type(exc).__name__}") from None
    try:
        body = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise CountRefused("log_unreadable", "read_log",
                           f"{path}: {type(exc).__name__}") from None
    lines = body.splitlines(keepends=True)
    last = len(lines) - 1
    records = 0
    user_records = 0
    without_id = 0
    ids = {}
    for number, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if number == last and not line.endswith("\n"):
                raise CountRefused("log_truncated", "read_log",
                                   f"{path}[{number + 1}]: a half last line") \
                    from None
            raise CountRefused("log_unreadable", "read_log",
                               f"{path}[{number + 1}]: not JSON") from None
        if not isinstance(record, dict):
            raise CountRefused("log_unreadable", "read_log",
                               f"{path}[{number + 1}]: a line that is not an "
                               f"object") from None
        records += 1
        for msg_id, text in _user_messages(record):
            user_records += 1
            if not msg_id:
                without_id += 1
                continue
            ids.setdefault(str(msg_id), set()).add(text_hash(text))
    if records == 0:
        raise CountRefused("log_empty", "read_log", str(path))
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw), "records": records,
            "user_records": user_records, "count": len(ids),
            "ids": {key: sorted(value) for key, value in ids.items()},
            "doubles": sorted(key for key, value in ids.items()
                              if len(value) > 1),
            "without_id": without_id}


def compare(log, stored_ids):
    """The log's ids against the store's, by id; never by total."""
    stored = {str(one) for one in stored_ids}
    logged = set(log["ids"])
    missing_in_store = sorted(logged - stored)
    missing_in_log = sorted(stored - logged)
    double = list(log["doubles"])
    return {"missing_in_store": missing_in_store,
            "missing_in_log": missing_in_log, "double": double,
            "without_id": log["without_id"],
            "records": log["user_records"], "distinct": log["count"],
            "log_count": log["count"], "store_count": len(stored),
            "match": not (missing_in_store or missing_in_log or double
                          or log["without_id"])}


def copy_to_custody(control_conn, sid, log_path, custody_dir, *, at=None,
                    reader=None):
    """Copy the log into custody, hash the bytes written, record the copy."""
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
    before = _stat_of(source, "copy_to_custody")
    if before[0] == 0:
        raise CountRefused("log_empty", "copy_to_custody", str(source))
    read = reader or (lambda path: Path(path).read_bytes())
    try:
        raw = read(source)
    except PermissionError:
        raise CountRefused("log_locked", "copy_to_custody", str(source)) from None
    except FileNotFoundError:
        raise CountRefused("log_missing", "copy_to_custody", str(source)) from None
    except OSError as exc:
        raise CountRefused("log_unreadable", "copy_to_custody",
                           f"{source}: {type(exc).__name__}") from None
    after = _stat_of(source, "copy_to_custody")
    if after != before or len(raw) != before[0]:
        raise CountRefused(
            "log_changed_during_copy", "copy_to_custody",
            f"{source}: {before[0]} bytes before, {len(raw)} read, "
            f"{after[0]} after")
    if not raw:
        raise CountRefused("log_empty", "copy_to_custody", str(source))
    digest = hashlib.sha256(raw).hexdigest()

    try:
        previous = control_conn.execute(
            "SELECT bytes FROM host_log_copies WHERE sid=? "
            "ORDER BY copied_at DESC, id DESC LIMIT 1", (session,)).fetchone()
    except sqlite3.Error as exc:
        raise _store_refusal("copy_to_custody", exc) from None
    if previous is not None and len(raw) < previous["bytes"]:
        raise CountRefused(
            "log_shrank", "copy_to_custody",
            f"{source}: {len(raw)} bytes now, {previous['bytes']} at this "
            f"session's last copy")

    target_dir = Path(custody_dir) / session
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CountRefused("custody_unwritable", "copy_to_custody",
                           f"{target_dir}: {type(exc).__name__}") from None
    destination = target_dir / source.name
    reused = False
    if destination.exists():
        try:
            existing = destination.read_bytes()
        except OSError as exc:
            raise CountRefused("custody_unwritable", "copy_to_custody",
                               f"{destination}: {type(exc).__name__}") from None
        if hashlib.sha256(existing).hexdigest() != digest:
            raise CountRefused(
                "custody_copy_exists", "copy_to_custody",
                f"{destination} holds other bytes; custody is append-only")
        reused = True
    else:
        try:
            with open(destination, "xb") as stream:
                stream.write(raw)
        except FileExistsError:
            raise CountRefused("custody_copy_exists", "copy_to_custody",
                               f"{destination} appeared while copying") from None
        except OSError as exc:
            raise CountRefused("custody_unwritable", "copy_to_custody",
                               f"{destination}: {type(exc).__name__}") from None

    info = read_log(destination)
    if info["sha256"] != digest:
        raise CountRefused("log_changed_during_copy", "copy_to_custody",
                           f"{destination} does not re-read as the bytes copied")
    row_id = "copy:%s:%s" % (session, digest)
    stamp = _stamp(at)
    role_counts = json.dumps({"records": info["records"],
                              "user_records": info["user_records"],
                              "distinct_ids": info["count"]}, sort_keys=True)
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
    comparison fails (an id in the log and not the store, the reverse, an id with
    two texts, an entry with no id), and 0 only when it holds.
    """
    session = _text(sid, "close_session", "session id")
    copy = copy_to_custody(control_conn, session, log_path, custody_dir,
                           at=at, reader=reader)
    info = copy["count"]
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
    """A trace connection for a path, or the connection already given."""
    if isinstance(handle, sqlite3.Connection):
        return handle, False
    if not isinstance(handle, (str, os.PathLike)):
        raise CountRefused(ifc.ARGUMENT_MISSING, "evidence_pass",
                           "a session needs its trace store")
    return state_schema.open_trace(Path(handle)), True


def evidence_pass(control_conn, sessions, lane_inputs=()):
    """The pass over every session: coverage complete and the count matched."""
    covered = {}
    for item in lane_inputs or ():
        if not isinstance(item, dict):
            raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                               "a lane input is an object")
        session = _text(item.get("session"), "evidence_pass", "a lane input session")
        ids = item.get("ids")
        if not isinstance(ids, (list, tuple, set)):
            raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                               "a lane input names its ids as a list")
        covered.setdefault(session, set()).update(str(one) for one in ids)
    specs, entries, counts, reasons = [], [], {}, []
    governor = []
    seen_governor = set()
    for item in sessions or ():
        if not isinstance(item, dict):
            raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                               "a session is an object")
        session = _text(item.get("session"), "evidence_pass", "a session id")
        log = item.get("log")
        if not isinstance(log, (str, os.PathLike)):
            raise CountRefused(ifc.ARGUMENT_MISSING, "evidence_pass",
                               f"no custody log for {session}")
        log = str(log)
        conn, own = _open_trace(item.get("trace"))
        try:
            stored = [row["message_id"] for row in conn.execute(
                "SELECT message_id FROM owner_messages WHERE session_id=? "
                "ORDER BY at, message_id", (session,))]
            unread = {row["message_id"]: row["unread_reason"] for row in
                      conn.execute("SELECT message_id, unread_reason FROM "
                                   "owner_messages WHERE session_id=? AND "
                                   "unread_reason IS NOT NULL", (session,))}
            for row in conn.execute(
                    "SELECT prompt_id, text_hash FROM governor_prompts "
                    "WHERE session_id=?", (session,)):
                if row["prompt_id"] not in seen_governor:
                    seen_governor.add(row["prompt_id"])
                    governor.append({"id": row["prompt_id"],
                                     "text_sha256": row["text_hash"]})
        except sqlite3.Error as exc:
            raise _store_refusal("evidence_pass", exc) from None
        finally:
            if own:
                conn.close()
        for extra in item.get("unread") or ():
            if not isinstance(extra, dict) or not extra.get("id"):
                raise CountRefused(ifc.REQUEST_INVALID, "evidence_pass",
                                   "an unread entry needs an id and a reason")
            unread.setdefault(str(extra["id"]), str(extra.get("reason") or ""))
        entries.append({"session": session, "captured_ids": stored,
                        "covered_ids": sorted(covered.get(session, set())),
                        "unread": [{"id": key, "reason": value}
                                   for key, value in sorted(unread.items())]})
        specs.append({"log": log, "session": session})
        try:
            row = control_conn.execute(
                "SELECT * FROM session_counts WHERE sid=? "
                "ORDER BY at DESC LIMIT 1", (session,)).fetchone()
        except sqlite3.Error as exc:
            raise _store_refusal("evidence_pass", exc) from None
        counts[session] = dict(row) if row is not None else None
    record = {"schema_version": 1, "sessions": entries,
              "governor_prompts": governor}
    result = owner_coverage.check_all(specs, record)
    for report in result["sessions"]:
        count = counts.get(report.session)
        if count is None:
            reasons.append("session %s has no count: not measured, not zero"
                           % report.session)
        elif count["mismatch"]:
            reasons.append("session %s: the count does not match the custody "
                           "copy (mismatch)" % report.session)
        if not report.coverage_complete:
            reasons.append(
                "session %s: %d uncovered, %d not captured, %d undumped window(s)"
                % (report.session, len(report.uncovered),
                   len(report.not_captured), len(report.windows)))
    for session in result["unmatched_sessions"]:
        reasons.append("the record names session %s and no log was read for it"
                       % session)
    complete = bool(specs) and not result["unmatched_sessions"] and all(
        report.coverage_complete for report in result["sessions"]) and all(
        count is not None and not count["mismatch"]
        for count in counts.values())
    return {"complete": complete,
            "sessions": [report.as_dict() for report in result["sessions"]],
            "unmatched_sessions": result["unmatched_sessions"],
            "counts": counts, "reasons": reasons}
