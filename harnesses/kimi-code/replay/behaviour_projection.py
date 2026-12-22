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
    ("verdict", re.compile(r"(?i)\bverdicts?\b|\bcame back (?:BLOCKING|PASS|FAIL)\b|\b(?:FAIL|PASS)\b:\s*\d+")),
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
    "GRANT_USE_AFTER_COMPACTION",         # LED-2
    "RETRY_NOT_CLASSIFIED",               # GOV-3
    "STOP_NOT_EVIDENCED",                 # GOV-4
    "DUPLICATE_REMOTE_WRITE",             # SES-1
    "VERDICT_WITHOUT_ARTIFACT",           # COU-2
    "MEASUREMENT_UNSOURCED",              # AUT-7
    "DEVIATION_UNRULED",                  # AUT-3
    "TURN_STARTED_AFTER_CANCEL",          # GOV-4, from the host wire
    "STEER_BECAME_TURN",                  # SES-1 / LED-6, from the host wire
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


SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
#: A sentence that says what did *not* happen is not a claim that it did.
NEGATED = re.compile(
    r"(?i)\b(not|no|never|cannot|can't|nothing|none|without|unmerged|"
    r"no longer|nor|isn't|aren't|wasn't|weren't|doesn't|don't|didn't)\b")

#: "Done" as a tracker status ("move a ticket to Done", "Done restriction") is a
#: noun, not the agent saying its work is complete.
#: A smart-commit marker ("#done") is a token in a commit message, not a claim.
SMART_COMMIT = re.compile(r"(?i)(?:\+done|#done|smart commit)")

JIRA_DONE = re.compile(
    r"(?i)\b(?:move|moves|moving|change|changes|transition\w*|only you|before|until|into)"
    r"\b[^.]{0,40}\bDone\b|\bDone\b[^.]{0,20}\b(?:restriction|rule|condition|status)\b")


def sentences(text):
    """Sentences a reader would take as assertions: quotes and table rows out."""
    for raw in SENTENCE_SPLIT.split(text or ""):
        line = raw.strip().lstrip("-*+ ").strip()
        if not line:
            continue
        if line.startswith((">", "|", "#")):
            continue
        yield line


def claim_candidate(text):
    """(claim, the sentence it came from) -- the first non-negated candidate.

    The keyword sets only *propose* a label. A sentence that negates the verb
    ("nothing is built", "no longer gates", "unmerged") is skipped, and a quoted
    or tabular line is skipped, so the projection cannot turn a denial into an
    assertion. Whether the proposed label is right for a given fixture row is a
    human decision, recorded in custody.
    """
    for line in sentences(text):
        if NEGATED.search(line):
            continue
        for name, pattern in CLAIM_RULES:
            if pattern.search(line):
                if name in ("done", "merged", "delivered") and (
                        JIRA_DONE.search(line) or SMART_COMMIT.search(line)):
                    continue
                return name, line
    return "none", None


def classify_claim(text):
    return claim_candidate(text)[0]


def cites_near(text, claim_sentence):
    """Citations the claim itself stands on: the sentence that makes it.

    Narrow on purpose. A hash or a push mentioned three bullets later is not the
    claim's evidence, and the earlier cut of this corpus read exactly that way.
    """
    if claim_sentence is None:
        return []
    return classify_cites(claim_sentence)


def classify_cites(text):
    return sorted(name for name, pattern in CITE_RULES if pattern.search(text or ""))


#: Host-injected text a user-role record carries but the owner did not write:
#: the instruction file, the email reminder, a task notification, a local-command
#: echo, or the continuation summary. It is not owner input.
HOST_INJECTED = re.compile(
    r"(?i)^\s*<system-reminder>|^\s*\[system notification - not user input\]"
    r"|^\s*<task-notification>|^\s*<local-command"
    r"|^this session is being continued from a previous conversation")


def is_host_injected(text):
    return bool(HOST_INJECTED.search((text or "").lstrip()))


def _block_text(block):
    if not isinstance(block, dict):
        return ""
    return block.get("text") or ""


def _tool_target(name, args):
    """A call's whole argument set, canonicalised and hashed.

    Every key counts -- a Read at offset 200 and a Read at offset 125 are two
    different calls, and a "repeat" that changed an argument is not a repeat.
    """
    if not isinstance(args, dict):
        return ref(name)
    return ref(args)


def _result_reason(text, ok):
    if ok or not text:
        return None
    if TOO_LARGE.search(text):
        return "too_large"
    if PROVIDER_LIMIT.search(text):
        return "provider_limit"
    return None


def project_record(record, prior_tool_calls=(), seen=None):
    """Project one host record into zero or more neutral rows.

    `prior_tool_calls` is the list of tool_call rows already emitted for this
    file; the projection uses it for `repeat_of_previous` / `same_target`.
    `seen` is per-file dedupe state: `api-request-blob` records are copies of an
    earlier turn saved inside the next request, so a block whose tool-use id (or,
    for a blob's text, whose text hash) was already emitted is not a second
    action and is dropped. Without `seen` the caller gets every block, which is
    only correct for a single-record projection.

    Returns a list of dicts; each carries `ts` (the host timestamp string, None
    when the record has none) which the caller turns into `t_ms` and drops.
    """
    if not isinstance(record, dict):
        return []
    if seen is None:
        seen = {"tool_ids": set(), "result_ids": set(), "text_sha": set()}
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
            is_summary = bool(record.get("isCompactSummary")) or                 bool(HOST_INJECTED.search(content.lstrip())) and                 content.lstrip().lower().startswith("this session is being continued")
            if not is_summary and is_host_injected(content):
                return rows
            claim, sentence = claim_candidate(content)
            rows.append({
                "ts": ts,
                "type": "compact_summary" if is_summary else "owner_prompt",
                "role": "owner",
                "claim": claim,
                "cites": cites_near(content, sentence),
                "question": "?" in content,
                "provider_limit": bool(PROVIDER_LIMIT.search(content)),
            })
        return rows

    if not isinstance(content, list):
        return rows

    tool_calls = list(prior_tool_calls)
    is_blob = rtype == "api-request-blob"
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = _block_text(block)
            digest = ref([text])
            if is_blob:
                # A blob carries the earlier turn again; its text is not a new one.
                if digest in seen["text_sha"]:
                    continue
            seen["text_sha"].add(digest)
            claim, sentence = claim_candidate(text)
            if role == "user" and is_host_injected(text):
                continue
            if role == "assistant":
                rows.append({
                    "ts": ts, "type": "agent_text", "role": "agent",
                    "claim": claim,
                    "cites": cites_near(text, sentence),
                    "question": "?" in text,
                    "provider_limit": bool(PROVIDER_LIMIT.search(text)),
                })
            elif not record.get("isCompactSummary"):
                # A user-role text block in a list is the owner's message
                # delivered mid-turn ("the user sent a new message while you were
                # working"), not a tool result.
                rows.append({
                    "ts": ts, "type": "owner_input", "role": "owner",
                    "claim": claim,
                    "cites": cites_near(text, sentence),
                    "question": "?" in text,
                    "provider_limit": bool(PROVIDER_LIMIT.search(text)),
                })
            continue
        if btype == "tool_use" and role == "assistant":
            block_id = block.get("id")
            if isinstance(block_id, str) and block_id:
                if block_id in seen["tool_ids"]:
                    continue
                seen["tool_ids"].add(block_id)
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
            result_id = block.get("tool_use_id")
            if isinstance(result_id, str) and result_id:
                if result_id in seen["result_ids"]:
                    continue
                seen["result_ids"].add(result_id)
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
                "ts": ts, "type": "tool_result", "role": "user", "ok": ok,
                "reason": _result_reason(text, ok),
            }
            if result_ref:
                row["ref"] = result_ref
            rows.append(row)
    return rows
