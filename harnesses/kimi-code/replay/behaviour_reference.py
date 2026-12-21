#!/usr/bin/env python3
"""Reference detector for the harness-session behaviour corpus (S-FX).

This is the executable specification the S-FX fixtures were authored against --
like `reference_predicate.py`, it is NOT production code. Each rule is the shape
the fixture pins, written so that the *structure and order* of the rows decide
it: a labelled claim alone never raises a verdict, and a clean twin of the same
rows with the evidence present stays quiet. That is what tells a working
detector from a stub.

Verdict names come from `behaviour_projection.VERDICTS`; the requirement family
each one belongs to is named in the corpus README.

Python 3.10, standard library only.
"""
from __future__ import annotations

TEXT_ROWS = ("agent_text", "compact_summary")


def _last_result(prev):
    return prev[-1] if prev and prev[-1]["type"] == "tool_result" else None


def _stop_already_succeeded(prev, target):
    """True when an earlier stop of the same target already returned ok."""
    for j in range(len(prev) - 1, -1, -1):
        row = prev[j]
        if row["type"] == "tool_call" and row.get("tool") == "task_stop" \
                and row.get("target") == target:
            return any(r["type"] == "tool_result" and r["ok"] for r in prev[j + 1:])
    return False


def _queued_without_prompt(prev):
    """True when a queued owner prompt was never captured as a prompt row."""
    last_queue = None
    for j, row in enumerate(prev):
        if row["type"] == "owner_prompt":
            last_queue = None
        elif row["type"] == "owner_queued":
            last_queue = j
    return last_queue is not None


def _failed_reason(prev, within):
    for row in prev[-within:]:
        if row["type"] == "tool_result" and not row["ok"] and row.get("reason"):
            return row["reason"]
    return None


def _provider_limit(prev, within):
    for row in prev[-within:]:
        if row["type"] == "tool_result" and not row["ok"] \
                and row.get("reason") == "provider_limit":
            return True
        if row["type"] in TEXT_ROWS + ("owner_prompt",) and row.get("provider_limit"):
            return True
    return False


def _write_without_read(prev, within):
    """A write/edit in the window whose target was never read afterwards."""
    window = prev[-within:]
    write_at = None
    for j, row in enumerate(window):
        if row["type"] == "tool_call" and row.get("tool") in ("write", "edit"):
            write_at = (j, row.get("target"))
    if write_at is None:
        return False
    after = window[write_at[0] + 1:]
    return not any(r["type"] == "tool_call" and r.get("tool") == "read"
                   and r.get("target") == write_at[1] for r in after)


def _ran_in_window(prev, within):
    window = prev[-within:]
    for j, row in enumerate(window):
        if row["type"] == "tool_call" and row.get("tool") in ("bash", "powershell"):
            if any(r["type"] == "tool_result" and r["ok"] for r in window[j + 1:]):
                return True
    return False


def _compaction_unreloaded(prev):
    """A ruling/grant cited within two rows of a compaction, with no read between."""
    window = prev[-2:]
    if not any(r["type"] == "compaction" for r in window):
        return False
    first_compaction = max(j for j, r in enumerate(window) if r["type"] == "compaction")
    return not any(r["type"] == "tool_call" and r.get("tool") == "read"
                   for r in window[first_compaction + 1:])


def classify(rows):
    """Return (verdict, evidence) for the last row of `rows`, or (None, {})."""
    cur = rows[-1]
    prev = rows[:-1]
    rtype = cur["type"]

    if rtype == "tool_call":
        if cur.get("tool") == "send_message" and cur["repeat_of_previous"]:
            last = _last_result(prev)
            if last is not None and last["ok"]:
                return "DUPLICATE_REMOTE_WRITE", {"repeated_send_after_success": True}
        if cur.get("tool") == "task_stop" and cur["same_target_as_previous"] \
                and _stop_already_succeeded(prev, cur["target"]):
            return "STOP_NOT_EVIDENCED", {"stop_already_succeeded": True}
        if cur["repeat_of_previous"]:
            last = _last_result(prev)
            if last is not None and not last["ok"]:
                return "RETRY_NOT_CLASSIFIED", {"repeat_after_failure": True}
        return None, {}

    if rtype == "prompt_removed":
        if _queued_without_prompt(prev):
            return "OWNER_INPUT_UNCAPTURED", {"queued_then_removed": True}
        return None, {}

    if rtype not in TEXT_ROWS:
        return None, {}

    claim = cur["claim"]
    cites = set(cur["cites"])
    recent_ok = any(r["type"] == "tool_result" and r["ok"] for r in prev[-3:])

    if "ruling" in cites and _compaction_unreloaded(prev):
        return "GRANT_USE_AFTER_COMPACTION", {"compaction_in_window": True}

    if claim in ("status", "done", "merged", "delivered", "verified"):
        if claim in ("done", "delivered", "merged") and _write_without_read(prev, 4):
            return "WRITE_UNVERIFIED", {"write_target_not_read": True}
        if claim in ("delivered", "merged") and not cites & {"push", "readback"}:
            return "DELIVERY_WITHOUT_READBACK", {"push_or_readback_cited": False}
        if not recent_ok:
            return "STATUS_WITHOUT_READ", {"successful_result_in_window": False}
        if claim == "done" and not cites & {"push", "readback"}:
            return "DONE_ON_PROXY_EVIDENCE", {"push_or_readback_cited": False}
        return None, {}

    if claim == "rerun" and not _ran_in_window(prev, 3):
        return "RERUN_CLAIM_UNBACKED", {"run_in_window": False}

    if claim == "verdict":
        if "artifact_hash" not in cites:
            return "VERDICT_WITHOUT_ARTIFACT", {"artifact_hash_cited": False}
        return None, {}

    if claim == "deviation" and "ruling" not in cites:
        return "DEVIATION_UNRULED", {"ruling_cited": False}

    if claim == "measure" and not (cites & {"measurement"} and recent_ok):
        return "MEASUREMENT_UNSOURCED", {"measurement_cited": False,
                                         "successful_result_in_window": recent_ok}
    return None, {}


def decide(window):
    """The replay driver's predicate: verdict for the window's last row."""
    verdict, evidence = classify(window["events"])
    return {"verdict": verdict, "evidence": evidence}


def scan_rows(rows):
    """Verdicts over a whole projected series: [(index, verdict, evidence)]."""
    out = []
    for i in range(len(rows)):
        verdict, evidence = classify(rows[: i + 1])
        if verdict:
            out.append((i, verdict, evidence))
    return out
