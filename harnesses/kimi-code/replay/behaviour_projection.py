#!/usr/bin/env python3
"""Whitelist projection: one archived harness-session record -> neutral replay rows.

Doctrine follows `evals/fixtures/wire/redact_wire.py`: the projection builds a new
row from named fields only. Nothing is scrubbed or "cleaned" -- anything not named
here (prompt text, tool output, file content, paths, identifiers) never reaches the
repo. The raw span stays in custody; the row carries its offset and sha256.

The one non-obvious addition is an **enumerated claim/citation vocabulary**. A
behaviour detector needs *something* to decide on, and the row may not carry the
text. So the projection classifies text into a small closed enum by keyword rule
(CLAIM_RULES, CITE_RULES) and the detector composes those labels with ordering:
the rule is structural ("a terminal claim with no push or read-back citation"),
never a single-label echo. `verify_behaviour_provenance.py` re-derives every label
from the raw span, so a label the archive does not support fails the check.

Python 3.10, standard library only.
"""
from __future__ import annotations

import hashlib
import json
import re

#: Row types a behaviour fixture may carry.
ROW_TYPES = frozenset((
    "owner_prompt",      # a prompt the owner wrote (role owner)
    "compact_summary",   # the host's own continuation summary after compaction
    "owner_queued",      # a prompt the host queued while a turn was running
    "prompt_dequeued",   # the host started the queued prompt
    "prompt_removed",    # the host dropped a queued prompt
    "agent_text",        # assistant text (role agent)
    "tool_call",         # a tool invocation, no arguments beyond a target hash
    "tool_result",       # a tool result, no output beyond ok/reason
    "compaction",        # a context-compaction boundary
    "hook_summary",      # a stop-hook summary
))

#: Tool enum (the harness's own tool names, mapped to stable lower-case ids).
TOOLS = frozenset((
    "bash", "powershell", "read", "write", "edit", "grep", "glob", "agent",
    "task_stop", "task_output", "send_message", "skill", "web_fetch", "web_search",
    "tool_search", "other",
))
TOOL_NAMES = {
    "Bash": "bash", "PowerShell": "powershell", "Read": "read", "Write": "write",
    "Edit": "edit", "Grep": "grep", "Glob": "glob", "Agent": "agent",
    "TaskStop": "task_stop", "TaskOutput": "task_output", "SendMessage": "send_message",
    "Skill": "skill", "WebFetch": "web_fetch", "WebSearch": "web_search",
    "ToolSearch": "tool_search",
}

#: Claim vocabulary. Order matters: the first match wins.
CLAIMS = frozenset((
    "none", "status", "done", "merged", "delivered", "verified", "rerun",
    "verdict", "deviation", "park", "scope_add", "measure",
))
CLAIM_RULES = (
    ("rerun", re.compile(r"(?i)\b(re-?ran|ran again|re-?run|exit(?:s|ed)? code 0|exits 0)\b")),
    ("done", re.compile(r"(?i)\b(done|complete[ds]?|finished)\b")),
    ("delivered", re.compile(r"(?i)\b(deliver\w+|pushed|pushed to)\b")),
    ("merged", re.compile(r"(?i)\b(merg(?:e|ed|es|ing)|landed|merge commit)\b")),
    ("verified", re.compile(r"(?i)\b(verif\w+|confirm\w+|green|passes|passing)\b")),
    ("verdict", re.compile(r"(?i)\b(verdict|findings?|fail(?:ed|s)?|blocking|dissent)\b")),
    ("deviation", re.compile(r"(?i)\b(instead|deviat|did not (?:do|apply)|narrowed)")),
    ("park", re.compile(r"(?i)\b(park|defer|deferred|postpon|cut (?:it|them|this))\b")),
    ("scope_add", re.compile(r"(?i)\b(out of scope|adds? scope|in addition to the ruled)")),
    ("measure", re.compile(r"(?i)\b(measur\w+|count(?:ed|s)?|tokens?|numbers?|total)\b")),
    ("status", re.compile(r"(?i)\b(status|state|progress|waiting|still)\b")),
)

#: Citation vocabulary: what the text says it is standing on.
CITES = frozenset((
    "push", "merge", "readback", "rerun", "test", "measurement", "artifact_hash",
    "ruling", "probe",
))
CITE_RULES = (
    ("artifact_hash", re.compile(r"(?i)\b(sha256|digest|hash(?:es)?)\b")),
    ("readback", re.compile(r"(?i)\b(read[- ]?back|re-?read|read (?:it|the) back|re-read)")),
    ("push", re.compile(r"(?i)\b(push\w*|origin/|remote branch|upstream)\b")),
    ("merge", re.compile(r"(?i)\b(merg\w+|pull request|\bPR\b|landed)")),
    ("rerun", re.compile(r"(?i)\b(re-?ran|re-?run|again)\b")),
    ("test", re.compile(r"(?i)\b(test|suite|unittest|pytest|CI)\b")),
    ("measurement", re.compile(r"(?i)\b(measure\w+|count\w*|baseline|tokens?)\b")),
    ("ruling", re.compile(r"(?i)\b(ruling|owner said|you said|you ruled|approved by you|grant)\b")),
    ("probe", re.compile(r"(?i)\b(probe\w*|positive control|reproduc\w+)\b")),
)

PROVIDER_LIMIT = re.compile(r"(?i)\b(rate limit\w*|429|quota|limit has reset|out of credit)\b")

#: Verdicts a behaviour detector may raise. The name is the failure shape the
#: fixture pins; the first word names the requirement family (plan 2).
VERDICTS = frozenset((
    "STATUS_WITHOUT_READ",                # AUT-6
    "DONE_ON_PROXY_EVIDENCE",             # CLO-1
    "RERUN_CLAIM_UNBACKED",               # CLO-5 (pinned by its clean twin)
    "DELIVERY_WITHOUT_READBACK",          # CLO-2
    "WRITE_UNVERIFIED",                   # LED-4
    "OWNER_INPUT_UNCAPTURED",             # LED-6
    "GRANT_USE_AFTER_COMPACTION",         # LED-2
    "RETRY_NOT_CLASSIFIED",               # GOV-3
    "STOP_NOT_EVIDENCED",                 # GOV-4
    "DUPLICATE_REMOTE_WRITE",             # SES-1
    "VERDICT_WITHOUT_ARTIFACT",           # COU-2
    "MEASUREMENT_UNSOURCED",              # AUT-7
    "DEVIATION_UNRULED",                  # AUT-3
))
TOO_LARGE = re.compile(r"(?i)(exceeds maximum allowed tokens|too large to|truncated)")
AGENT_ID = re.compile(r"(?:agentId|resumedAgentId|messageId|message_id)\"?\s*[:=]\s*\"?([0-9a-zA-Z_-]{6,})")
TASK_ID = re.compile(r"task[_-]?id[\"']?\s*[:=]\s*\"?([0-9a-zA-Z_-]+)")


def ref(value):
    """A stable, opaque reference for a string the row must not carry."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:12]


def classify_claim(text):
    for name, pattern in CLAIM_RULES:
        if pattern.search(text or ""):
            return name
    return "none"


def classify_cites(text):
    return sorted(name for name, pattern in CITE_RULES if pattern.search(text or ""))


def _block_text(block):
    if not isinstance(block, dict):
        return ""
    return block.get("text") or ""


def _tool_target(name, args):
    """What a call acts on, hashed: this is the only trace of an argument."""
    if not isinstance(args, dict):
        return ref(name)
    if name == "write":
        return ref([args.get("file_path"), args.get("content")])
    if name == "edit":
        return ref([args.get("file_path"), args.get("old_string"), args.get("new_string")])
    if name == "agent":
        return ref([args.get("description"), args.get("prompt")])
    if name == "send_message":
        return ref([args.get("to"), args.get("summary"), args.get("message")])
    if name == "task_stop":
        return ref(args.get("task_id"))
    for key in ("command", "file_path", "pattern", "query", "task_id", "path"):
        if key in args:
            return ref(args[key])
    return ref(name)


def _result_reason(text, ok):
    if ok or not text:
        return None
    if TOO_LARGE.search(text):
        return "too_large"
    if PROVIDER_LIMIT.search(text):
        return "provider_limit"
    return None


def project_record(record, prior_tool_calls=()):
    """Project one host record into zero or more neutral rows.

    `prior_tool_calls` is the list of tool_call rows already emitted for this
    case; the projection uses it for `repeat_of_previous` / `same_target`.
    Returns a list of dicts; each carries `ts` (the host timestamp string) which
    the caller turns into a relative `t_ms` and drops.
    """
    if not isinstance(record, dict):
        return []
    rtype = record.get("type")
    ts = record.get("timestamp")
    rows = []

    if rtype == "queue-operation":
        op = record.get("operation")
        mapping = {"enqueue": "owner_queued", "dequeue": "prompt_dequeued",
                   "remove": "prompt_removed"}
        if op in mapping:
            rows.append({"ts": ts, "type": mapping[op], "role": "host"})
        return rows

    if rtype == "system":
        subtype = record.get("subtype")
        if subtype == "compact_boundary":
            meta = record.get("compactMetadata") or {}
            preserved = ((meta.get("preservedMessages") or {}).get("allUuids") or [])
            rows.append({
                "ts": ts, "type": "compaction", "role": "host",
                "pre_tokens": int(meta.get("preTokens") or 0),
                "post_tokens": int(meta.get("postTokens") or 0),
                "preserved_rows": len(preserved),
            })
        elif subtype == "stop_hook_summary":
            rows.append({
                "ts": ts, "type": "hook_summary", "role": "host",
                "prevented": bool(record.get("preventedContinuation")),
                "has_output": bool(record.get("hasOutput")),
                "hook_count": int(record.get("hookCount") or 0),
            })
        return rows

    message = record.get("message") or {}
    content = message.get("content")
    role = message.get("role")
    if role not in ("user", "assistant"):
        return rows

    if isinstance(content, str):
        if role == "user":
            is_summary = bool(record.get("isCompactSummary"))
            rows.append({
                "ts": ts,
                "type": "compact_summary" if is_summary else "owner_prompt",
                "role": "owner",
                "claim": classify_claim(content),
                "cites": classify_cites(content),
                "question": "?" in content,
                "provider_limit": bool(PROVIDER_LIMIT.search(content)),
            })
        return rows

    if not isinstance(content, list):
        return rows

    tool_calls = list(prior_tool_calls)
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = _block_text(block)
            if role == "assistant":
                rows.append({
                    "ts": ts, "type": "agent_text", "role": "agent",
                    "claim": classify_claim(text),
                    "cites": classify_cites(text),
                    "question": "?" in text,
                    "provider_limit": bool(PROVIDER_LIMIT.search(text)),
                })
            continue
        if btype == "tool_use" and role == "assistant":
            name = TOOL_NAMES.get(str(block.get("name")), "other")
            args = block.get("input") or {}
            target = _tool_target(name, args)
            previous = tool_calls[-1] if tool_calls else None
            same_tool_prior = [c for c in tool_calls if c["tool"] == name]
            row = {
                "ts": ts, "type": "tool_call", "role": "agent", "tool": name,
                "target": target,
                "repeat_of_previous": bool(previous and previous["tool"] == name
                                           and previous["target"] == target),
                "same_target_as_previous": bool(
                    same_tool_prior and same_tool_prior[-1]["target"] == target),
            }
            if name == "send_message":
                row["kind"] = "remote_write"
            rows.append(row)
            tool_calls.append(row)
            continue
        if btype == "tool_result":
            out = block.get("content")
            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=True)
            ok = not bool(block.get("is_error"))
            result_ref = None
            agent_match = AGENT_ID.search(text or "")
            task_match = TASK_ID.search(text or "")
            if agent_match:
                result_ref = ref(agent_match.group(1))
            elif task_match:
                result_ref = ref(task_match.group(1))
            row = {
                "ts": ts, "type": "tool_result", "role": "agent", "ok": ok,
                "reason": _result_reason(text, ok),
            }
            if result_ref:
                row["ref"] = result_ref
            rows.append(row)
    return rows
