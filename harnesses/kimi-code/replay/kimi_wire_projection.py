#!/usr/bin/env python3
"""Projection adapter for Kimi Code host sessions (Kimi wire format).

A different source family from the Claude transcripts: the wire is a stream of
typed events (`turn.prompt`, `prompt.steered`, `turn.cancel`, `prompt.aborted`,
`interruptionReminder.*`, `turn.ended`, and `context.append_loop_event` carrying
`content.part`, `tool.call`, `tool.result`). This adapter maps them into the same
neutral row schema the Claude projection produces, so one detector and one
fixture format cover both.

Attribution is the point of several rows here:

* a prompt's role comes from its **origin**: `user` is the owner; `task`, `cron`
  and a notify trigger are the host, not a person. A background-task notification
  arrives as a `prompt.steered` with a `task:<id>:<status>` message id and opens a
  turn of its own; that is the host talking.
* an aborted prompt says **who** aborted it and **whether it was queued**: an
  abort after a cancel is the host clearing the cancelled turn's prompt; an abort
  with no cancel beside it is the caller dropping a queued prompt, and a prompt
  aborted before its own turn opened was queued.

What it deliberately does not project: `metadata`, `usage.record`,
`step.begin`/`step.end`, tool discovery, file-history events, and every
`context.append_message` whose `origin.kind` is an injection. No row carries
text: a prompt or steer is a hashed reference, a tool call is a hash of its whole
argument set, a result is ok/reason only.

Python 3.10, standard library only.
"""
from __future__ import annotations

import json

from behaviour_projection import (PROVIDER_LIMIT, TOOL_NAMES, claim_candidate,
                                 cites_near, is_host_injected, ref)

ORIGIN_KINDS = frozenset(("user", "task", "cron_job", "skill_activation", "notify",
                          "other"))
CANCEL_REASONS = frozenset(("user_cancelled", "other"))
END_REASONS = frozenset(("completed", "cancelled", "failed", "other"))
ABORTED_BY = frozenset(("queue_abort", "turn_cancel"))

#: How close a cancel has to be to an abort for the abort to be the host clearing
#: the cancelled turn's prompt. The spike's measured gaps are tens of milliseconds.
CANCEL_ABORT_WINDOW_MS = 2_000


def _enum(value, allowed, default="other"):
    return value if value in allowed else default


def _origin_kind(record):
    """The row's origin: a notify trigger is the host even when kind says user."""
    origin = record.get("origin") or {}
    kind = origin.get("kind")
    trigger = record.get("trigger")
    if kind == "user" and trigger == "notify":
        return "notify"
    return _enum(kind, ORIGIN_KINDS)


def _role_for(origin_kind):
    return "owner" if origin_kind == "user" else "host"


def _first_text(content):
    if isinstance(content, str):
        return content
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            return block.get("text") or ""
    return ""


def _content_part(part, time_ms):
    """A content part -> rows (text only; images and tool blocks are skipped)."""
    if not isinstance(part, dict) or part.get("type") != "text":
        return []
    text = part.get("text") or ""
    claim, sentence = claim_candidate(text)
    return [{"ts": time_ms, "type": "agent_text", "role": "agent", "claim": claim,
             "cites": cites_near(text, sentence), "question": "?" in text,
             "provider_limit": bool(PROVIDER_LIMIT.search(text))}]


def _tool_call(event, time_ms):
    name = TOOL_NAMES.get(str(event.get("name")), "other")
    args = event.get("args")
    if not isinstance(args, dict):
        args = {"raw": str(args)}
    row = {"ts": time_ms, "type": "tool_call", "role": "agent", "tool": name,
           "target": ref(args), "repeat_of_previous": False,
           "same_target_as_previous": False}
    if name == "send_message":
        row["kind"] = "remote_write"
    return row


def _tool_result(event, time_ms):
    ok = not bool(event.get("isError")) and not bool(event.get("error"))
    text = event.get("content")
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=True) if text is not None else ""
    reason = None
    if not ok and text:
        if "exceeds" in text or "too large" in text.lower():
            reason = "too_large"
        elif PROVIDER_LIMIT.search(text):
            reason = "provider_limit"
    return {"ts": time_ms, "type": "tool_result", "role": "user", "ok": ok,
            "reason": reason}


def new_seen():
    return {"ids": set(), "turn_prompt_ids": set(), "last_cancel_ms": None}


def project_event(record, seen=None):
    """Project one wire record into zero or more neutral rows."""
    if not isinstance(record, dict):
        return []
    if seen is None:
        seen = new_seen()
    kind = record.get("type")
    rows = []
    time_ms = record.get("time")

    if kind == "turn.prompt":
        prompt_id = record.get("promptId")
        if isinstance(prompt_id, str):
            if prompt_id in seen["ids"]:
                return []
            seen["ids"].add(prompt_id)
            seen["turn_prompt_ids"].add(prompt_id)
        origin_kind = _origin_kind(record)
        rows.append({"ts": time_ms, "type": "turn_prompt",
                     "role": _role_for(origin_kind), "ref": ref(prompt_id),
                     "turn": int(record.get("turnId") or 0),
                     "origin_kind": origin_kind})
        return rows

    if kind == "prompt.steered":
        message_id = record.get("messageId")
        host_notice = isinstance(message_id, str) and message_id.startswith("task:")
        origin_kind = "task" if host_notice else "user"
        rows.append({"ts": time_ms, "type": "prompt_steered",
                     "role": _role_for(origin_kind), "ref": ref(message_id),
                     "active_ref": ref(record.get("activePromptId")),
                     "origin_kind": origin_kind})
        return rows

    if kind == "turn.cancel":
        seen["last_cancel_ms"] = time_ms
        rows.append({"ts": time_ms, "type": "turn_cancel", "role": "host",
                     "turn": int(record.get("turnId") or 0),
                     "cancel_reason": _enum(record.get("reason"), CANCEL_REASONS)})
        return rows

    if kind == "prompt.aborted":
        prompt_id = record.get("promptId")
        cancel = seen.get("last_cancel_ms")
        turned = prompt_id in seen["turn_prompt_ids"] if isinstance(prompt_id, str) else True
        near_cancel = (cancel is not None and time_ms is not None
                       and 0 <= time_ms - cancel <= CANCEL_ABORT_WINDOW_MS)
        rows.append({"ts": time_ms, "type": "prompt_aborted", "role": "host",
                     "ref": ref(prompt_id),
                     "aborted_by": "turn_cancel" if near_cancel else "queue_abort",
                     "queued": not turned})
        return rows

    if kind == "interruptionReminder.recorded":
        rows.append({"ts": time_ms, "type": "interruption_recorded", "role": "host",
                     "turn": int(record.get("turnId") or 0)})
        return rows

    if kind == "turn.ended":
        rows.append({"ts": time_ms, "type": "turn_ended", "role": "host",
                     "turn": int(record.get("turnId") or 0),
                     "end_reason": _enum(record.get("reason"), END_REASONS)})
        return rows

    if kind == "context.append_message":
        message = record.get("message") or {}
        origin = (message.get("origin") or {}).get("kind")
        if origin != "user":
            return []  # an injection is the host talking, not the owner
        message_id = message.get("id")
        if isinstance(message_id, str) and message_id in seen["ids"]:
            return []  # the same prompt turn.prompt already opened
        text = _first_text(message.get("content"))
        if is_host_injected(text):
            return []
        rows.append({"ts": time_ms, "type": "owner_input", "role": "owner",
                     "claim": "none", "cites": [], "question": "?" in text,
                     "provider_limit": bool(PROVIDER_LIMIT.search(text))})
        return rows

    if kind == "context.append_loop_event":
        event = record.get("event") or {}
        etype = event.get("type")
        if etype == "content.part":
            rows.extend(_content_part(event.get("part") or {}, time_ms))
        elif etype == "tool.call":
            rows.append(_tool_call(event, time_ms))
        elif etype == "tool.result":
            rows.append(_tool_result(event, time_ms))
        return rows

    return []
