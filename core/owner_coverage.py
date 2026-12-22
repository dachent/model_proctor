#!/usr/bin/env python3
"""The LED-6 owner-message coverage check (plan 4.3 S11-inc R8).

The count oracle is the host log itself, not the capture parser. A message is
the owner's when its role is `user` and its origin is the owner's: the host's
injections (`<system-reminder>`, tool announcements) and task notifications are
not owner input, and `turn.prompt` / `context.append_message` are one message,
not two, so they dedupe by id. A governor prompt enters the same log as a user
message; it is excluded by its recorded id **and** the hash of the recorded
text, and the same id with other text is unattributed -- a copied id is not an
owner message and not the governor's either. A user message that matches no
recorded id is reported as unattributed, never claimed as the owner's.

The pass is complete only when every owner message of the log is captured, is in
at least one lane input, or is listed as unread with a reason; everything else
is reported: the uncovered messages, the stretches with no lane input at all
(a gap of an hour or more between uncovered messages, or a run of them), the
messages the capture missed, the ids a lane input claims that the log does not
hold, and the sessions the record does not cover. A missing, empty or unreadable
log or record refuses; nothing reads as empty.

The raw logs are evidence: they are opened read-only here and no text of theirs
is written anywhere. The report carries ids, stamps and counts.

Python 3.10, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

import sweeper

#: A run of uncovered messages within this gap is one undumped window.
WINDOW_GAP_MS = 60 * 60 * 1000


class CoverageRefused(RuntimeError):
    """A log or a record the check refuses; `code` names why."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass
class Message:
    id: str
    at_ms: Optional[int]
    sha256: str


@dataclass
class Report:
    session: str
    log: str
    total: int = 0
    owner_ids: List[str] = field(default_factory=list)
    uncovered: List[Dict[str, Any]] = field(default_factory=list)
    not_captured: List[Dict[str, Any]] = field(default_factory=list)
    not_covered: List[Dict[str, Any]] = field(default_factory=list)
    unread: List[Dict[str, Any]] = field(default_factory=list)
    unknown_coverage: List[str] = field(default_factory=list)
    governor: List[str] = field(default_factory=list)
    unattributed: List[str] = field(default_factory=list)
    missing_sessions: List[str] = field(default_factory=list)
    windows: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return (self.total > 0 and not self.uncovered and not self.not_captured
                and not self.unattributed and not self.missing_sessions)

    def summary(self) -> str:
        head = ("%s: session %s, %d owner messages, %d uncovered, %d not "
                "captured, %d unattributed, %d undumped window(s)"
                % ("COMPLETE" if self.complete else "INCOMPLETE", self.session,
                   self.total, len(self.uncovered), len(self.not_captured),
                   len(self.unattributed), len(self.windows)))
        lines = [head]
        if self.total == 0:
            lines.append("  no owner message in the log: an empty input is not a "
                         "complete pass")
        for item in self.uncovered:
            lines.append("  uncovered: %s at %s" % (item["id"], item.get("at_ms")))
        for item in self.not_captured:
            lines.append("  not captured: %s at %s" % (item["id"], item.get("at_ms")))
        for item in self.unread:
            lines.append("  unread with a reason: %s -- %s" % (item["id"],
                                                               item["reason"]))
        for window in self.windows:
            lines.append("  undumped window: %s -> %s (%d message(s))"
                         % (window["start_ms"], window["end_ms"], window["count"]))
        for msg_id in self.unattributed:
            lines.append("  unattributed: %s (no recorded id, or a recorded id "
                         "with other text)" % msg_id)
        for msg_id in self.unknown_coverage:
            lines.append("  a lane input claims %s, which the log does not hold"
                         % msg_id)
        for session in self.missing_sessions:
            lines.append("  the record names session %s, which no log here holds"
                         % session)
        for note in self.notes:
            lines.append("  %s" % note)
        return "\n".join(lines)

    def as_dict(self) -> Dict[str, Any]:
        return {"session": self.session, "log": self.log, "complete": self.complete,
                "total": self.total, "uncovered": self.uncovered,
                "not_captured": self.not_captured, "not_covered": self.not_covered,
                "unread": self.unread, "unknown_coverage": self.unknown_coverage,
                "governor": self.governor, "unattributed": self.unattributed,
                "missing_sessions": self.missing_sessions,
                "windows": self.windows, "notes": self.notes}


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


def _text_of(parts) -> str:
    out = []
    for part in parts or ():
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            out.append(part["text"])
    return "".join(out)


def _messages(path: Path) -> List[Message]:
    if not path.exists():
        raise CoverageRefused("log_missing", str(path))
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise CoverageRefused("log_unreadable",
                              f"{path}: {type(exc).__name__}") from None
    if size == 0:
        raise CoverageRefused("log_empty", str(path))
    component = _reparse_component(Path(os.path.abspath(str(path))))
    if component is not None:
        raise CoverageRefused("log_refused",
                              f"{component} is a reparse point and is not followed")
    found: Dict[str, Message] = {}
    read_any = False
    try:
        with open(path, encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                read_any = True
                try:
                    record = json.loads(line)
                except ValueError:
                    raise CoverageRefused(
                        "log_unreadable", f"{path}[{number}]: not JSON") from None
                if not isinstance(record, dict):
                    continue
                kind = record.get("type")
                if kind == "turn.prompt":
                    origin = (record.get("origin") or {}).get("kind")
                    if origin != "user":
                        continue
                    msg_id = record.get("promptId")
                    text = _text_of(record.get("input"))
                elif kind == "context.append_message":
                    message = record.get("message") or {}
                    origin = (message.get("origin") or {}).get("kind")
                    if message.get("role") != "user" or origin != "user":
                        continue
                    msg_id = message.get("id")
                    text = _text_of(message.get("content"))
                else:
                    continue
                if not msg_id:
                    continue
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                at = record.get("time")
                previous = found.get(msg_id)
                if previous is None or previous.at_ms is None:
                    found[msg_id] = Message(str(msg_id), at, digest)
    except OSError as exc:
        raise CoverageRefused("log_unreadable",
                              f"{path}: {type(exc).__name__}") from None
    if not read_any:
        raise CoverageRefused("log_empty", str(path))
    return sorted(found.values(), key=lambda item: (item.at_ms or 0, item.id))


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
    return data


def _ids(session: Dict[str, Any], key: str) -> List[str]:
    value = session.get(key) or []
    if not isinstance(value, list):
        raise CoverageRefused("record_invalid", f"{key} is not a list")
    return [str(item) for item in value]


def _window_runs(uncovered: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Runs of uncovered messages with no covered message between them."""
    runs: List[Dict[str, Any]] = []
    current: List[Dict[str, Any]] = []
    for item in uncovered:
        at = item.get("at_ms")
        if current and (at is None or current[-1].get("at_ms") is None
                        or at - current[-1]["at_ms"] > WINDOW_GAP_MS):
            if len(current) > 1:
                runs.append(current)
            current = []
        current.append(item)
    if len(current) > 1:
        runs.append(current)
    return [{"start_ms": run[0].get("at_ms"), "end_ms": run[-1].get("at_ms"),
             "count": len(run),
             "ids": [item["id"] for item in run]} for run in runs]


def check(spec: Dict[str, Any], record, pass_sessions: Optional[Sequence[str]] = None) -> Report:
    """One session's coverage, against the log and the record."""
    if not isinstance(spec, dict) or not spec.get("log"):
        raise CoverageRefused("spec_invalid", "a session spec needs a log")
    session_id = str(spec.get("session") or Path(spec["log"]).parent.parent.parent.name)
    log = Path(spec["log"])
    report = Report(session=session_id, log=str(log))
    messages = _messages(log)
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

    governor = {}
    for prompt in data.get("governor_prompts") or []:
        if isinstance(prompt, dict) and prompt.get("id"):
            governor[str(prompt["id"])] = prompt.get("text_sha256")

    owner: List[Message] = []
    for message in messages:
        if message.id in governor:
            if governor[message.id] == message.sha256:
                report.governor.append(message.id)
            else:
                report.unattributed.append(message.id)
            continue
        owner.append(message)
    report.total = len(owner)
    report.owner_ids = [item.id for item in owner]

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
        at = message.at_ms
        if message.id not in captured:
            report.not_captured.append({"id": message.id, "at_ms": at})
        if message.id not in covered and message.id not in unread:
            report.uncovered.append({"id": message.id, "at_ms": at})
            report.not_covered.append({"id": message.id, "at_ms": at})
        if message.id in unread:
            report.unread.append({"id": message.id,
                                  "reason": unread[message.id]})
    owner_ids = set(report.owner_ids)
    report.unknown_coverage = sorted(covered - owner_ids)
    report.windows = _window_runs(report.uncovered)
    return report


def check_all(specs: Iterable[Dict[str, Any]], record) -> Dict[str, Any]:
    """Every session's report, and the pass verdict over all of them."""
    reports = [check(spec, record) for spec in specs]
    return {"complete": bool(reports) and all(item.complete for item in reports),
            "sessions": reports}


def _summary_of(pass_result) -> str:
    lines = []
    for report in pass_result["sessions"]:
        lines.append(report.summary())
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
                        "sessions": [item.as_dict()
                                     for item in result["sessions"]]},
                       indent=2) + "\n", encoding="utf-8")
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
