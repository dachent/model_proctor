#!/usr/bin/env python3
"""The LED-6 owner-message coverage check (plan 4.3 S11-inc R8).

**Every user message is accounted for, by id and text, or it is reported.** The
oracle is the host log itself, not the capture parser:

* a message of the owner is a `turn.prompt` or a `context.append_message` whose
  role is `user` **and** whose origin is the owner's (`origin.kind == "user"`);
* the host's own injections and task notifications are not owner input;
* one message is one `(id, text hash)` pair, so a prompt and the message it is
  appended as are one message, not two;
* a record with **no id**, with **no origin**, with an **unknown origin**, or with
  an id that also appears **with other text**, is *unattributed* -- never counted
  as the owner's without a second source, and never dropped;
* a governor prompt is excluded by its recorded id **and** the hash of the
  recorded text; the same id with other text is unattributed.

The pass is COMPLETE only when every owner message -- and every unattributed user
message -- is captured, is in at least one lane input, or is listed as unread with
a reason. Everything else is reported: the uncovered messages, the stretches with
no lane input at all (a gap of an hour or more, or a longer run), the messages the
capture missed, the ids a lane input claims that the log does not hold, the
sessions the record names without a log, and the unattributed messages with their
reason. A missing, empty or unreadable log or record refuses; a log line that is
not a JSON object is a named refusal, not a skip.

The raw logs are evidence: they are opened read-only here and no text of theirs is
written anywhere. The report carries ids, stamps, counts and reasons.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import datetime
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import sweeper

#: A run of uncovered messages within this gap is one undumped window.
WINDOW_GAP_MS = 60 * 60 * 1000

#: The host's own origins: not the owner's, and not unattributed either.
HOST_ORIGINS = ("injection", "task", "cron_job", "skill_activation",
                "system_trigger")


class CoverageRefused(RuntimeError):
    """A log or a record the check refuses; `code` names why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class Message:
    id: Optional[str]
    at_ms: Optional[int]
    sha256: str
    reason: str = ""          # non-empty: unattributed, with this reason
    text_only: bool = True    # a message with a non-text part is never governor


def _whole_seconds(value):
    """A stored UTC stamp as whole seconds, or None when it is not one."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return int(parsed.replace(tzinfo=datetime.timezone.utc).timestamp())


@dataclass
class Report:
    session: str
    log: str
    total: int = 0
    user_records: int = 0
    owner_ids: List[str] = field(default_factory=list)
    uncovered: List[Dict[str, Any]] = field(default_factory=list)
    not_captured: List[Dict[str, Any]] = field(default_factory=list)
    unread: List[Dict[str, Any]] = field(default_factory=list)
    unknown_coverage: List[str] = field(default_factory=list)
    governor: List[str] = field(default_factory=list)
    unattributed: List[Dict[str, Any]] = field(default_factory=list)
    missing_sessions: List[str] = field(default_factory=list)
    unmatched_sessions: List[str] = field(default_factory=list)
    windows: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    recorded_uncovered: List[str] = field(default_factory=list)

    @property
    def unattributed_not_covered(self) -> List[Dict[str, Any]]:
        return [item for item in self.unattributed if item.get("uncovered")]

    @property
    def coverage_complete(self) -> bool:
        """Every user message is captured and covered, or listed unread.

        A session whose user messages are **all** matched governor prompts has
        no owner message (R20) and is complete: the log carries a user message
        and every one of them is the governor's recorded own. A log with no user
        message at all stays incomplete.
        """
        clean = (not self.uncovered and not self.not_captured
                 and not self.unattributed_not_covered
                 and not self.missing_sessions and not self.unmatched_sessions)
        if self.total == 0:
            return bool(self.user_records) and clean
        return clean

    @property
    def complete(self) -> bool:
        """Coverage complete **and** every message attributable (R21).

        Under one shared credential a user message that matches no recorded
        prompt id may be the owner's or another holder of the token's, so a
        session with one is reported INCOMPLETE even when it is covered: the
        report is the evidence, and it never claims the owner's.
        """
        return self.coverage_complete and not self.unattributed

    def summary(self) -> str:
        if self.total == 0:
            attribution = "nothing to attribute"
        elif self.unattributed:
            attribution = "unattributed"
        else:
            attribution = "attributed"
        head = ("%s: session %s, %d owner message(s), %d uncovered, %d not "
                "captured, %d unattributed (%d of them uncovered), coverage %s, "
                "attribution %s, %d undumped window(s)"
                % ("COMPLETE" if self.complete else "INCOMPLETE", self.session,
                   self.total, len(self.uncovered), len(self.not_captured),
                   len(self.unattributed), len(self.unattributed_not_covered),
                   "complete" if self.coverage_complete else "incomplete",
                   attribution, len(self.windows)))
        lines = [head]
        if self.total == 0:
            lines.append("  no owner message in the log: every user message is a "
                         "recorded governor prompt" if self.user_records else
                         "  no user message in the log: an empty input is not a "
                         "complete pass")
        for item in self.uncovered:
            lines.append("  uncovered: %s at %s%s"
                         % (item["id"], item.get("at_ms"),
                            " (in the plan's recorded uncovered list)"
                            if item.get("recorded") else ""))
        for item in self.not_captured:
            lines.append("  not captured: %s at %s" % (item["id"], item.get("at_ms")))
        for item in self.unread:
            lines.append("  unread with a reason: %s -- %s" % (item["id"],
                                                               item["reason"]))
        for item in self.unattributed:
            state = "not covered" if item.get("uncovered") else "covered"
            lines.append("  unattributed: %s at %s -- %s (%s)"
                         % (item.get("id") or "(no id)", item.get("at_ms"),
                            item["reason"], state))
        for window in self.windows:
            lines.append("  undumped window: %s (%d message(s), %d of them in "
                         "the plan's recorded 44)"
                         % (window.get("label", "%s -> %s" % (window["start_ms"],
                                                              window["end_ms"])),
                            window["count"], window.get("recorded", 0)))
        for msg_id in self.unknown_coverage:
            lines.append("  a lane input claims %s, which the log does not hold"
                         % msg_id)
        for session in self.missing_sessions:
            lines.append("  the record names session %s, which no log here holds"
                         % session)
        for session in self.unmatched_sessions:
            lines.append("  the record names session %s and no log was read for it"
                         % session)
        for note in self.notes:
            lines.append("  %s" % note)
        return "\n".join(lines)

    def as_dict(self) -> Dict[str, Any]:
        return {"session": self.session, "log": self.log, "complete": self.complete,
                "coverage_complete": self.coverage_complete,
                "total": self.total, "user_records": self.user_records,
                "owner_ids": self.owner_ids,
                "recorded_uncovered": self.recorded_uncovered,
                "uncovered": self.uncovered,
                "not_captured": self.not_captured, "unread": self.unread,
                "unknown_coverage": self.unknown_coverage,
                "governor": self.governor, "unattributed": self.unattributed,
                "missing_sessions": self.missing_sessions,
                "unmatched_sessions": self.unmatched_sessions,
                "windows": self.windows, "notes": self.notes}


def _content_of(parts) -> Tuple[str, str]:
    """The text of the parts and the canonical form of everything not text.

    The same spelling as the capture and the count: a string is itself, text
    parts are joined, and any other part is canonicalised beside them so two
    messages that differ only by an image are two messages.
    """
    if isinstance(parts, str):
        return parts, ""
    if not isinstance(parts, (list, tuple)) and parts is not None:
        raise _Skip("content that is not a string or a list")
    text, extra = [], []
    for part in parts or ():
        if isinstance(part, dict) and part.get("type") == "text" \
                and isinstance(part.get("text"), str):
            text.append(part["text"])
        elif isinstance(part, dict):
            extra.append(json.dumps(part, sort_keys=True, ensure_ascii=False))
        elif part is not None:
            extra.append(json.dumps(part, sort_keys=True, ensure_ascii=False))
    return "".join(text), "\x00".join(extra)


def _text_of(parts) -> str:
    return _content_of(parts)[0]


def _identity(text: str, extra: str) -> str:
    material = text if not extra else text + "\x01" + extra
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


def _origin_of(record, where: str):
    """The origin kind; an origin that is not an object skips the record."""
    origin = record.get("origin")
    if origin is None:
        return None
    if not isinstance(origin, dict):
        raise _Skip(f"an origin that is not an object at {where}")
    return origin.get("kind")


def _task_ids(records) -> set:
    """The ids of the host's own notices, from its own task-origin records."""
    out = set()
    for _, record in records:
        try:
            if record.get("type") == "turn.prompt":
                if _origin_of(record, "log") != "task":
                    continue
                if isinstance(record.get("promptId"), str):
                    out.add(record["promptId"])
            elif record.get("type") == "context.append_message":
                message = record.get("message")
                if isinstance(message, dict) and _origin_of(message, "log") == "task" \
                        and isinstance(message.get("id"), str):
                    out.add(message["id"])
        except CoverageRefused:
            continue
    return out


class _Skip(Exception):
    """One record the coverage cannot read; skipped unless it is fatal."""

    def __init__(self, detail, fatal=False):
        self.fatal = fatal
        super().__init__(detail)


def _one_record(record, where, task_ids):
    """`(role_user, origin, id, text, extra)` for one record, or `_Skip`."""
    kind = record.get("type")
    if kind == "turn.prompt":
        return (True, _origin_of(record, where), record.get("promptId"),
                *_content_of(record.get("input")))
    if kind == "prompt.steered":
        listed = record.get("promptIds") or []
        if not isinstance(listed, list):
            raise _Skip("promptIds is not a list")
        msg_id = record.get("messageId") or next(iter(listed), None)
        ids = [msg_id] + [one for one in listed if one != msg_id]
        if any(isinstance(one, str) and one.startswith("task:")
               and one in task_ids for one in ids):
            return (False, "task", msg_id, "", "")
        return (True, "user", msg_id, *_content_of(record.get("content")))
    if kind == "context.append_message":
        message = record.get("message")
        if not isinstance(message, dict):
            raise _Skip("no message object", fatal=True)
        origin = _origin_of(message, where)
        role = message.get("role")
        if not isinstance(role, str) or not role.strip():
            raise _Skip("an append_message whose message has no role")
        return (role.casefold() == "user", origin, message.get("id"),
                *_content_of(message.get("content")))
    return (False, None, None, "", "")


def _candidates(path: Path):
    """Every user-role record, as owner / host / unattributed, and its count."""
    if not os.path.exists(sweeper.extended_path(path)):
        raise CoverageRefused("log_missing", str(path))
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        raise CoverageRefused("log_refused",
                              f"{component} is a reparse point and is not followed")
    try:
        with open(sweeper.extended_path(path), "rb") as stream:
            raw = stream.read()
    except PermissionError:
        raise CoverageRefused("log_locked", str(path)) from None
    except OSError as exc:
        raise CoverageRefused("log_unreadable",
                              f"{path}: {type(exc).__name__}") from None
    if not raw:
        raise CoverageRefused("log_empty", str(path))
    try:
        body = raw.decode("utf-8")
    except UnicodeError as exc:
        raise CoverageRefused("log_unreadable",
                              f"{path}: {type(exc).__name__}") from None
    if body.startswith("\ufeff"):
        body = body[1:]
    lines = body.split("\n")
    newline_ended = raw.endswith(b"\n")
    records: List[Tuple[int, Dict[str, Any]]] = []
    for index, line in enumerate(lines):
        if line.endswith("\r"):
            line = line[:-1]
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if index == len(lines) - 1 and not newline_ended:
                raise CoverageRefused(
                    "log_unreadable", f"{path}[{index + 1}]: a half last line") \
                    from None
            raise CoverageRefused(
                "log_unreadable", f"{path}[{index + 1}]: not JSON") from None
        if not isinstance(record, dict):
            raise CoverageRefused(
                "log_unreadable",
                f"{path}[{index + 1}]: a line that is not an object") from None
        records.append((index + 1, record))
    if not records:
        raise CoverageRefused("log_empty", str(path))
    task_ids = _task_ids(records)

    owner: Dict[Tuple[str, str], Message] = {}
    unattributed: List[Dict[str, Any]] = []
    ids_with_texts: Dict[str, set] = {}
    user_records = 0
    for number, record in records:
        where = f"{path}[{number}]"
        try:
            role_user, origin, msg_id, text, extra = _one_record(
                record, where, task_ids)
        except _Skip as exc:
            if exc.fatal:
                raise CoverageRefused("log_unreadable",
                                      f"{where}: {exc}") from None
            continue          # a problem of one record; the count names it
        if not role_user:
            continue
        at = record.get("time")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or \
                (isinstance(at, float) and not math.isfinite(at)):
            at = None
        digest = _identity(text, extra)
        if not msg_id:
            if origin in HOST_ORIGINS:
                continue
            user_records += 1
            unattributed.append({"id": None, "at_ms": at, "text_only": not extra,
                                 "reason": "user message with no id"})
            continue
        if origin is None:
            user_records += 1
            unattributed.append({"id": str(msg_id), "at_ms": at,
                                 "text_only": not extra,
                                 "reason": "user message with no origin"})
            ids_with_texts.setdefault(str(msg_id), set()).add(digest)
            continue
        if origin != "user":
            if origin in HOST_ORIGINS:
                continue          # the host's own text, not the owner's
            user_records += 1
            unattributed.append({"id": str(msg_id), "at_ms": at,
                                 "text_only": not extra,
                                 "reason": f"unknown origin {origin!r}"})
            ids_with_texts.setdefault(str(msg_id), set()).add(digest)
            continue
        user_records += 1
        ids_with_texts.setdefault(str(msg_id), set()).add(digest)
        key = (str(msg_id), digest)
        previous = owner.get(key)
        message = Message(str(msg_id), at, digest)
        message.text_only = not extra
        if previous is None or previous.at_ms is None:
            owner[key] = message
    messages = sorted(owner.values(), key=lambda item: (item.at_ms or 0, item.id))
    for msg_id, digests in ids_with_texts.items():
        if len(digests) > 1:
            for message in messages:
                if message.id == msg_id:
                    message.reason = ("the same id carries more than one text; the "
                                      "id alone does not attribute it")
            unattributed.extend(
                {"id": msg_id, "at_ms": message.at_ms, "text_only": False,
                 "reason": "the same id carries more than one text"}
                for message in messages if message.id == msg_id)
    return messages, unattributed, len(records), user_records


def _reparse_component(path: Path) -> Optional[Path]:
    """The first reparse point on the way to `path`, itself included.

    A log reached through a junction is another tree's log; counting it would
    report the wrong session's owner messages (a junction is not a symlink to
    `os.path.islink`; `core/sweeper.py` has the shipped test).
    """
    for item in [path] + list(path.parents):
        if sweeper.is_reparse_point(item):
            return item
    return None


def _load_record(record) -> Dict[str, Any]:
    if isinstance(record, dict):
        data = record
    else:
        path = Path(record)
        if not path.is_file():
            raise CoverageRefused("record_missing", str(path))
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise CoverageRefused("record_unreadable",
                                  f"{path}: {type(exc).__name__}") from None
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        raise CoverageRefused("record_invalid",
                              "the record is not {\"sessions\": [...]}")
    seen = set()
    for entry in data["sessions"]:
        if not isinstance(entry, dict) or not entry.get("session"):
            raise CoverageRefused("record_invalid", "a session entry has no session")
        if str(entry["session"]) in seen:
            raise CoverageRefused("record_invalid",
                                  "two entries for session %s" % entry["session"])
        seen.add(str(entry["session"]))
    return data


def _ids(session: Dict[str, Any], key: str) -> List[str]:
    value = session.get(key) or []
    if not isinstance(value, list):
        raise CoverageRefused("record_invalid", f"{key} is not a list")
    return [str(item) for item in value]


def _label(session: str, window: Dict[str, Any]) -> str:
    """A window as the plan names one: session, date, start and end."""
    def stamp(value):
        if value is None:
            return "?"
        import datetime
        return datetime.datetime.utcfromtimestamp(value / 1000).strftime(
            "%Y-%m-%d %H:%M:%S")
    start, end = stamp(window.get("start_ms")), stamp(window.get("end_ms"))
    return "%s %s..%s (UTC)" % (session[:8], start, end)


def _window_runs(ordered: List[Tuple[Dict[str, Any], bool]]) -> List[Dict[str, Any]]:
    """Runs of consecutive uncovered messages: a covered one breaks a run.

    `ordered` is every owner message in log order with a flag saying whether a
    lane input covered it. A run breaks at a covered message and at a gap of more
    than an hour between two uncovered ones.
    """
    runs: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    for item, uncovered in ordered:
        if not uncovered:
            if current:
                runs.append(current)
                current = []
            continue
        at = item.get("at_ms")
        if current and (at is None or current[-1].get("at_ms") is None
                        or at - current[-1]["at_ms"] > WINDOW_GAP_MS):
            runs.append(current)
            current = []
        current.append(item)
    if current:
        runs.append(current)
    return [{"start_ms": run[0].get("at_ms"), "end_ms": run[-1].get("at_ms"),
             "count": len(run), "ids": [item.get("id") for item in run]}
            for run in runs]


def check(spec: Dict[str, Any], record) -> Report:
    """One session's coverage, against the log and the record."""
    if not isinstance(spec, dict) or not spec.get("log"):
        raise CoverageRefused("spec_invalid", "a session spec needs a log")
    log = Path(spec["log"])
    session_id = str(spec.get("session") or log.parent.parent.parent.name)
    report = Report(session=session_id, log=str(log))
    messages, unattributed, _, user_records = _candidates(log)
    report.user_records = user_records
    data = _load_record(record)
    sessions = {str(entry.get("session")): entry for entry in data["sessions"]
                if isinstance(entry, dict)}
    entry = sessions.get(session_id)
    if entry is None:
        report.missing_sessions = sorted(sessions)
        report.total = len(messages)
        report.owner_ids = [item.id for item in messages]
        report.notes.append("no coverage entry for this session")
        return report

    report.recorded_uncovered = [str(item) for item in
                                 (data.get("recorded_uncovered") or [])]
    governor = {}
    for prompt in data.get("governor_prompts") or []:
        if not isinstance(prompt, dict) or not prompt.get("id"):
            continue
        if str(prompt.get("session") or "") != session_id:
            continue          # another session's prompt attributes nothing here
        governor[str(prompt["id"])] = (prompt.get("text_sha256"),
                                       prompt.get("at"))

    def governor_verdict(message: Message):
        """True / a reason word / None when the id is not recorded at all."""
        recorded = governor.get(message.id)
        if recorded is None:
            return None
        recorded_hash, recorded_at = recorded
        if not message.text_only or recorded_hash != message.sha256:
            return "other-text"
        at_seconds = _whole_seconds(recorded_at)
        if message.at_ms is None or at_seconds is None:
            return "no-time"
        if at_seconds > int(message.at_ms // 1000):
            return "recorded-later"
        return True

    owner: List[Message] = []
    for message in messages:
        verdict = governor_verdict(message)
        if verdict is True:
            report.governor.append(message.id)
            continue
        if verdict == "other-text":
            report.unattributed.append({
                "id": message.id, "at_ms": message.at_ms,
                "reason": "a recorded prompt id with other text"})
            continue
        if verdict == "recorded-later":
            report.unattributed.append({
                "id": message.id, "at_ms": message.at_ms,
                "reason": "the prompt was recorded after the message"})
            continue
        if verdict == "no-time":
            report.unattributed.append({
                "id": message.id, "at_ms": message.at_ms,
                "reason": "the message carries no time, so no recorded prompt "
                          "can be shown to precede it"})
            continue
        if message.reason:
            report.unattributed.append({"id": message.id,
                                        "at_ms": message.at_ms,
                                        "reason": message.reason})
            continue
        owner.append(message)
    report.total = len(owner)
    report.owner_ids = sorted({item.id for item in owner})
    for item in unattributed:
        if item["id"] is not None and item["id"] in report.governor:
            continue          # skipped only on the id **and** the hash
        report.unattributed.append(dict(item))

    captured = set(_ids(entry, "captured_ids"))
    covered = set(_ids(entry, "covered_ids"))
    unread = {}
    for item in entry.get("unread") or []:
        if not isinstance(item, dict) or not item.get("id"):
            raise CoverageRefused("record_invalid", "an unread entry needs an id")
        reason = str(item.get("reason") or "").strip()
        if not reason:
            report.notes.append("unread entry %s carries no reason and does not "
                                "account for the message" % item["id"])
            continue
        unread[str(item["id"])] = reason
    for message in owner:
        if message.id not in captured:
            report.not_captured.append({"id": message.id, "at_ms": message.at_ms})
        if message.id not in covered and message.id not in unread:
            report.uncovered.append({"id": message.id, "at_ms": message.at_ms,
                                     "recorded": message.id in
                                     set(report.recorded_uncovered)})
        if message.id in unread:
            report.unread.append({"id": message.id, "reason": unread[message.id]})
    for message in owner:
        report.unattributed.append({
            "id": message.id, "at_ms": message.at_ms,
            "reason": "no recorded prompt id: the owner's, or another holder of "
                      "the token's (R21)"})
    for item in report.unattributed:
        msg_id = item.get("id")
        item["uncovered"] = not (msg_id and (msg_id in covered or msg_id in unread))
    report.unknown_coverage = sorted(covered - set(report.owner_ids)
                                     - set(report.governor)
                                     - {item.get("id") for item in
                                        report.unattributed if item.get("id")})
    uncovered_ids = {item["id"] for item in report.uncovered}
    ordered = [({"id": message.id, "at_ms": message.at_ms},
                message.id in uncovered_ids) for message in owner]
    report.windows = _window_runs(ordered)
    for window in report.windows:
        window["label"] = _label(report.session, window)
        window["recorded"] = sum(1 for item in report.uncovered
                                 if item.get("recorded")
                                 and window["start_ms"] <= (item.get("at_ms") or 0)
                                 <= window["end_ms"])
    if report.unattributed:
        report.notes.append(
            "attribution cannot be complete before S2/P09: no second source "
            "identifies the owner's messages yet, so a user message with no "
            "recorded prompt id is listed as unattributed (R21), never counted "
            "as the owner's. S2/P09 brings the reconcile against the custody copy "
            "of the host log, which is the second source this check reads")
    return report


def check_all(specs: Iterable[Dict[str, Any]], record) -> Dict[str, Any]:
    """Every session's report, and the pass verdict over all of them."""
    specs = list(specs)
    reports = [check(spec, record) for spec in specs]
    read = {report.session for report in reports}
    data = _load_record(record)
    named = {str(entry.get("session")) for entry in data["sessions"]
             if isinstance(entry, dict)}
    unmatched = sorted(named - read)
    for report in reports:
        report.unmatched_sessions = unmatched
    return {"complete": bool(reports) and not unmatched
            and all(item.complete for item in reports),
            "sessions": reports, "unmatched_sessions": unmatched}


def _summary_of(pass_result) -> str:
    lines = [report.summary() for report in pass_result["sessions"]]
    for session in pass_result["unmatched_sessions"]:
        lines.append("the record names session %s and no log was read for it"
                     % session)
    lines.append("the pass is %s" % ("COMPLETE" if pass_result["complete"]
                                     else "INCOMPLETE"))
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log", action="append", default=[],
                        help="a host wire log (repeatable)")
    parser.add_argument("--session", action="append", default=[],
                        help="the session id of the matching --log (repeatable)")
    parser.add_argument("--coverage", required=True,
                        help="the coverage record (JSON)")
    parser.add_argument("--out", help="write the report JSON here")
    args = parser.parse_args(argv)

    if not args.log:
        print("log_missing: no --log given", file=sys.stderr)
        return 2
    specs = []
    for index, log in enumerate(args.log):
        session = args.session[index] if index < len(args.session) else ""
        specs.append({"log": log, "session": session or None})
    try:
        result = check_all(specs, args.coverage)
    except CoverageRefused as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return 2
    print(_summary_of(result))
    if args.out:
        Path(args.out).write_text(
            json.dumps({"complete": result["complete"],
                        "unmatched_sessions": result["unmatched_sessions"],
                        "sessions": [item.as_dict()
                                     for item in result["sessions"]]},
                       indent=2) + "\n", encoding="utf-8")
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
