#!/usr/bin/env python3
"""Replay case-file schema: strict validation for the regression corpus (TOOL-039, #110).

Same doctrine as core/task_schema.py: strict types, known keys only, bools are
never numbers. A malformed fixture must fail loudly at load time — a silently
degraded replay is a false green on the exact incidents this corpus pins.

What the schema deliberately does NOT check: probe sample MAGNITUDES. Negative
CPU and impossible write ages are valid fixture content (class
monitor_measurement_failure); detecting them is the predicate's job (#109),
not the loader's.

Python 3.10, standard library only.
"""
from __future__ import annotations

import time

from behaviour_projection import CITES as CITE_NAMES
from behaviour_projection import CLAIMS as CLAIM_NAMES
from behaviour_projection import TOOLS as TOOL_NAMES
from behaviour_projection import VERDICTS as BEHAVIOUR_VERDICTS
from kimi_wire_projection import ABORTED_BY, CANCEL_REASONS, END_REASONS, ORIGIN_KINDS

CASE_SCHEMA_VERSION = 1

#: The class of a harness-session behaviour fixture (S-FX). Its rows carry no
#: text: provenance (source file, offset, length, sha256) plus enumerated
#: features only, so a row can be checked against the archived span it came
#: from and can never carry a tool output or a file's content.
BEHAVIOUR_CLASS = "harness_session_behaviour"

#: The five incident classes the kill-predicate corpus covers. Kept exactly as
#: it was: `tests/test_corpus.py` holds `corpus/` to this set, and the behaviour
#: corpus is a separate class with its own directory and its own tests.
KNOWN_CLASSES = frozenset((
    "completion_before_stall_kill",   # 2026-09-01 x2: success, then stall-killed
    "killed_after_success",           # 2026-09-12: killed 46s after success
    "monitor_measurement_failure",    # 2026-09-16/17: SMB-stat self-hang et al.
    "maxminutes_healthy_slow_run",    # 2026-08-25 x3: wall-clock kills of a live run
    "control_genuine_wedge",          # 2026-09-25 attempts 06/07: real wedge, must kill
))

#: Every class a case file may declare.
ALL_CLASSES = KNOWN_CLASSES | frozenset((BEHAVIOUR_CLASS,))

#: Event keys a behaviour case may name: the failure shape, per plan 5.
BEHAVIOUR_EVENT_KEYS = frozenset((
    "AUT6-status-without-read",        # a verification claim with no producing run
    "COU2-verdict-without-artifact",   # a reviewer verdict with no artifact hash
    "CTL4-hooks-observed",             # stop hooks observed to fire (clean control)
    "GOV3-retry-unclassified",         # only a synthetic seed names this shape
    "GOV4-turn-after-cancel",          # a turn starts right after a cancel
    "SES1-steer-became-turn",          # a steer lands as a new turn, not in the run
    "CTL4-interruption-recorded",      # the interruption reminder was recorded
    "LED6-owner-input-uncaptured",     # the owner's mid-turn message as its own row
    "LED6-host-notification-not-owner",  # a task notification is the host's, not a steer
))

BEHAVIOUR_SEEDS = frozenset(("recorded", "synthetic"))

BEHAVIOUR_ROLES = frozenset(("owner", "agent", "host", "user"))

EVENT_TYPES = frozenset((
    "dispatch_open", "progress", "probe", "completion_evidence",
))

COMPLETION_CHANNELS = frozenset(("envelope_completed", "progress_eof"))

_TOP_KEYS = frozenset(("schema_version", "case_id", "incident_date", "class",
                       "source_note", "dispatch", "events", "expect"))
_DISPATCH_KEYS = frozenset(("agent", "timeout_s", "max_minutes"))
_EXPECT_KEYS = frozenset(("kill", "reason", "kill_window_s", "evidence_keys",
                          "measurement_degraded", "backstop_crossed"))
_EVENT_KEYS = {
    "dispatch_open": frozenset(("t", "type")),
    "progress": frozenset(("t", "type", "bytes_written")),
    "probe": frozenset(("t", "type", "probe_ok", "cpu_percent",
                        "last_write_age_s", "stack_frames")),
    "completion_evidence": frozenset(("t", "type", "channel")),
}


class CaseSchemaError(Exception):
    """A replay fixture the harness must refuse. `field` names the offender."""

    def __init__(self, field, detail):
        super().__init__(f"{field}: {detail}")
        self.field = field
        self.detail = detail


def _require_str(value, field):
    if not isinstance(value, str) or not value.strip():
        raise CaseSchemaError(field, "must be a non-empty string")


def _require_bool(value, field):
    # bool is an int subclass; keep the A12 trap out of the corpus.
    if not isinstance(value, bool):
        raise CaseSchemaError(
            field, f"must be a boolean, not {type(value).__name__}: {value!r}")


def _require_num(value, field, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CaseSchemaError(field, f"must be a number, not {value!r}")
    if minimum is not None and value < minimum:
        raise CaseSchemaError(field, f"must be >= {minimum}, not {value!r}")


def _reject_unknown(obj, known, field):
    extra = sorted(set(obj) - known)
    if extra:
        raise CaseSchemaError(field, f"unknown keys: {', '.join(extra)}")


def _validate_dispatch(dispatch):
    if not isinstance(dispatch, dict):
        raise CaseSchemaError("dispatch", "must be an object")
    _reject_unknown(dispatch, _DISPATCH_KEYS, "dispatch")
    _require_str(dispatch.get("agent"), "dispatch.agent")
    _require_num(dispatch.get("timeout_s"), "dispatch.timeout_s", minimum=0)
    if dispatch.get("max_minutes") is not None:
        _require_num(dispatch["max_minutes"], "dispatch.max_minutes", minimum=0)


def _validate_event(ev, i, prev_t):
    field = f"events[{i}]"
    if not isinstance(ev, dict):
        raise CaseSchemaError(field, "must be an object")
    etype = ev.get("type")
    if etype not in EVENT_TYPES:
        raise CaseSchemaError(f"{field}.type", f"unknown event type {etype!r}")
    _reject_unknown(ev, _EVENT_KEYS[etype], field)
    _require_num(ev.get("t"), f"{field}.t", minimum=0)
    if prev_t is not None and ev["t"] < prev_t:
        raise CaseSchemaError(f"{field}.t",
                              f"must be non-decreasing (previous {prev_t})")
    if etype == "progress":
        b = ev.get("bytes_written")
        if isinstance(b, bool) or not isinstance(b, int) or b < 0:
            raise CaseSchemaError(f"{field}.bytes_written",
                                  f"must be an integer >= 0, not {b!r}")
    elif etype == "probe":
        _require_bool(ev.get("probe_ok"), f"{field}.probe_ok")
        if ev["probe_ok"]:
            # Magnitudes unchecked ON PURPOSE: impossible samples are the
            # 2026-09-16/17 fixture content.
            _require_num(ev.get("cpu_percent"), f"{field}.cpu_percent")
            _require_num(ev.get("last_write_age_s"), f"{field}.last_write_age_s")
            frames = ev.get("stack_frames")
            if frames is not None:
                if (not isinstance(frames, list)
                        or not all(isinstance(f, str) and f for f in frames)):
                    raise CaseSchemaError(
                        f"{field}.stack_frames",
                        "must be null or an array of non-empty strings")
        else:
            for key in ("cpu_percent", "last_write_age_s", "stack_frames"):
                if key in ev:
                    raise CaseSchemaError(
                        f"{field}.{key}", "must be absent when probe_ok is false")
    elif etype == "completion_evidence":
        if ev.get("channel") not in COMPLETION_CHANNELS:
            raise CaseSchemaError(
                f"{field}.channel",
                f"must be one of {sorted(COMPLETION_CHANNELS)}")
    return ev["t"]


def _validate_expect(expect, case_class=None):
    if not isinstance(expect, dict):
        raise CaseSchemaError("expect", "must be an object")
    if case_class == BEHAVIOUR_CLASS:
        _validate_behaviour_expect(expect)
        return
    _reject_unknown(expect, _EXPECT_KEYS, "expect")
    _require_bool(expect.get("kill"), "expect.kill")
    if expect["kill"]:
        _require_str(expect.get("reason"), "expect.reason")
        window = expect.get("kill_window_s")
        if not isinstance(window, list) or len(window) != 2:
            raise CaseSchemaError("expect.kill_window_s", "must be [lo_s, hi_s]")
        _require_num(window[0], "expect.kill_window_s", minimum=0)
        _require_num(window[1], "expect.kill_window_s", minimum=0)
        if not window[0] < window[1]:
            raise CaseSchemaError("expect.kill_window_s", "lo must be < hi")
        keys = expect.get("evidence_keys")
        if (not isinstance(keys, list) or not keys
                or not all(isinstance(k, str) and k for k in keys)):
            raise CaseSchemaError("expect.evidence_keys",
                                  "must be a non-empty array of strings")
    else:
        for opt in ("measurement_degraded", "backstop_crossed"):
            if opt in expect:
                _require_bool(expect[opt], f"expect.{opt}")


_BEHAVIOUR_TOP_KEYS = frozenset(("schema_version", "case_id", "incident_date", "class",
                                 "source_note", "dispatch", "events", "expect",
                                 "event_shape", "seed", "undecided"))
_BEHAVIOUR_EXPECT_KEYS = frozenset(("verdict", "must_precede_row", "detector"))
_BEHAVIOUR_SOURCE_KEYS = frozenset(("file", "offset", "length", "sha256"))
_SHA256 = frozenset("0123456789abcdef")
_BEHAVIOUR_BASE = frozenset(("t_ms", "type", "role", "source", "clock_backwards"))
_BEHAVIOUR_ROW_KEYS = {
    "turn_prompt": _BEHAVIOUR_BASE | {"ref", "turn", "origin_kind"},
    "prompt_steered": _BEHAVIOUR_BASE | {"ref", "active_ref", "origin_kind"},
    "turn_cancel": _BEHAVIOUR_BASE | {"turn", "cancel_reason"},
    "prompt_aborted": _BEHAVIOUR_BASE | {"ref", "aborted_by", "queued"},
    "interruption_recorded": _BEHAVIOUR_BASE | {"turn"},
    "turn_ended": _BEHAVIOUR_BASE | {"turn", "end_reason"},
    "owner_prompt": _BEHAVIOUR_BASE | {"claim", "cites", "question", "provider_limit"},
    "owner_input": _BEHAVIOUR_BASE | {"claim", "cites", "question", "provider_limit"},
    "compact_summary": _BEHAVIOUR_BASE | {"claim", "cites", "question", "provider_limit"},
    "agent_text": _BEHAVIOUR_BASE | {"claim", "cites", "question", "provider_limit"},
    "owner_queued": _BEHAVIOUR_BASE,
    "prompt_dequeued": _BEHAVIOUR_BASE,
    "prompt_removed": _BEHAVIOUR_BASE,
    "tool_call": _BEHAVIOUR_BASE | {"tool", "target", "repeat_of_previous",
                                     "same_target_as_previous", "kind"},
    "tool_result": _BEHAVIOUR_BASE | {"ok", "reason", "ref"},
    "compaction": _BEHAVIOUR_BASE | {"pre_tokens", "post_tokens", "preserved_rows"},
    "hook_summary": _BEHAVIOUR_BASE | {"prevented", "has_output", "hook_count"},
}


def _validate_behaviour_source(source, field):
    if not isinstance(source, dict):
        raise CaseSchemaError(field, "must be an object")
    _reject_unknown(source, _BEHAVIOUR_SOURCE_KEYS, field)
    _require_str(source.get("file"), f"{field}.file")
    for key in ("offset", "length"):
        value = source.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise CaseSchemaError(f"{field}.{key}", f"must be an integer, not {value!r}")
        if value < 0 or (key == "length" and value == 0):
            raise CaseSchemaError(f"{field}.{key}", f"must be positive, not {value!r}")
    digest = source.get("sha256")
    if (not isinstance(digest, str) or len(digest) != 64
            or not set(digest) <= _SHA256):
        raise CaseSchemaError(f"{field}.sha256",
                              "must be 64 lower-case hex characters")


def _validate_behaviour_event(ev, i, prev_t):
    field = f"events[{i}]"
    if not isinstance(ev, dict):
        raise CaseSchemaError(field, "must be an object")
    rtype = ev.get("type")
    if rtype not in _BEHAVIOUR_ROW_KEYS:
        raise CaseSchemaError(f"{field}.type", f"unknown row type {rtype!r}")
    _reject_unknown(ev, _BEHAVIOUR_ROW_KEYS[rtype], field)
    t = ev.get("t_ms")
    if t is not None and (isinstance(t, bool) or not isinstance(t, int)):
        raise CaseSchemaError(
            f"{field}.t_ms",
            f"must be null (no stamp of its own) or an integer, not {t!r}")
    # Stamps are the record's own and can run backwards (a request blob repeats
    # an earlier turn). Order is the file order; the flag says the clock moved
    # back, and the schema does not pretend otherwise by clamping.
    _require_bool(ev.get("clock_backwards", False), f"{field}.clock_backwards")
    if ev.get("role") not in BEHAVIOUR_ROLES:
        raise CaseSchemaError(f"{field}.role",
                              f"must be one of {sorted(BEHAVIOUR_ROLES)}")
    _validate_behaviour_source(ev.get("source"), f"{field}.source")

    if rtype in ("owner_prompt", "owner_input", "compact_summary", "agent_text"):
        claim = ev.get("claim")
        if claim not in CLAIM_NAMES:
            raise CaseSchemaError(f"{field}.claim",
                                  f"must be one of {sorted(CLAIM_NAMES)}")
        cites = ev.get("cites")
        if (not isinstance(cites, list)
                or not all(isinstance(c, str) and c in CITE_NAMES for c in cites)):
            raise CaseSchemaError(f"{field}.cites",
                                  f"must be an array from {sorted(CITE_NAMES)}")
        _require_bool(ev.get("question"), f"{field}.question")
        if "provider_limit" in ev:
            _require_bool(ev["provider_limit"], f"{field}.provider_limit")
    elif rtype == "tool_call":
        if ev.get("tool") not in TOOL_NAMES:
            raise CaseSchemaError(f"{field}.tool",
                                  f"must be one of {sorted(TOOL_NAMES)}")
        _require_str(ev.get("target"), f"{field}.target")
        _require_bool(ev.get("repeat_of_previous"), f"{field}.repeat_of_previous")
        _require_bool(ev.get("same_target_as_previous"),
                      f"{field}.same_target_as_previous")
        if "kind" in ev and ev["kind"] != "remote_write":
            raise CaseSchemaError(f"{field}.kind", "must be 'remote_write' when present")
    elif rtype == "tool_result":
        _require_bool(ev.get("ok"), f"{field}.ok")
        if "reason" in ev and ev["reason"] not in (None, "too_large", "provider_limit"):
            raise CaseSchemaError(
                f"{field}.reason",
                "must be null, 'too_large' or 'provider_limit'")
        if "ref" in ev and ev["ref"] is not None:
            _require_str(ev["ref"], f"{field}.ref")
    elif rtype == "compaction":
        for key in ("pre_tokens", "post_tokens", "preserved_rows"):
            _require_num(ev.get(key), f"{field}.{key}", minimum=0)
    elif rtype == "turn_prompt":
        _require_str(ev.get("ref"), f"{field}.ref")
        _require_num(ev.get("turn"), f"{field}.turn", minimum=0)
        if ev.get("origin_kind") not in ORIGIN_KINDS:
            raise CaseSchemaError(f"{field}.origin_kind",
                                  f"must be one of {sorted(ORIGIN_KINDS)}")
    elif rtype == "prompt_steered":
        _require_str(ev.get("ref"), f"{field}.ref")
        _require_str(ev.get("active_ref"), f"{field}.active_ref")
        if ev.get("origin_kind") not in ORIGIN_KINDS:
            raise CaseSchemaError(f"{field}.origin_kind",
                                  f"must be one of {sorted(ORIGIN_KINDS)}")
    elif rtype == "turn_cancel":
        _require_num(ev.get("turn"), f"{field}.turn", minimum=0)
        if ev.get("cancel_reason") not in CANCEL_REASONS:
            raise CaseSchemaError(f"{field}.cancel_reason",
                                  f"must be one of {sorted(CANCEL_REASONS)}")
    elif rtype == "prompt_aborted":
        _require_str(ev.get("ref"), f"{field}.ref")
        if ev.get("aborted_by") not in ABORTED_BY:
            raise CaseSchemaError(f"{field}.aborted_by",
                                  f"must be one of {sorted(ABORTED_BY)}")
        _require_bool(ev.get("queued"), f"{field}.queued")
    elif rtype == "interruption_recorded":
        _require_num(ev.get("turn"), f"{field}.turn", minimum=0)
    elif rtype == "turn_ended":
        _require_num(ev.get("turn"), f"{field}.turn", minimum=0)
        if ev.get("end_reason") not in END_REASONS:
            raise CaseSchemaError(f"{field}.end_reason",
                                  f"must be one of {sorted(END_REASONS)}")
    elif rtype == "hook_summary":
        _require_bool(ev.get("prevented"), f"{field}.prevented")
        _require_bool(ev.get("has_output"), f"{field}.has_output")
        _require_num(ev.get("hook_count"), f"{field}.hook_count", minimum=0)
    return t


def _validate_behaviour_expect(expect):
    _reject_unknown(expect, _BEHAVIOUR_EXPECT_KEYS, "expect")
    _require_str(expect.get("detector"), "expect.detector")
    verdict = expect.get("verdict")
    target = expect.get("must_precede_row")
    if verdict is None:
        if target is not None:
            raise CaseSchemaError("expect.must_precede_row",
                                  "must be null when no verdict is expected")
        return
    if verdict not in BEHAVIOUR_VERDICTS:
        raise CaseSchemaError("expect.verdict",
                              f"must be null or one of {sorted(BEHAVIOUR_VERDICTS)}")
    if isinstance(target, bool) or not isinstance(target, int) or target < 0:
        raise CaseSchemaError("expect.must_precede_row",
                              f"must be an integer >= 0, not {target!r}")


def _validate_behaviour_case(case):
    _reject_unknown(case, _BEHAVIOUR_TOP_KEYS, "case")
    if case.get("event_shape") not in BEHAVIOUR_EVENT_KEYS:
        raise CaseSchemaError("event_shape",
                              f"must be one of {sorted(BEHAVIOUR_EVENT_KEYS)}")
    if case.get("seed") not in BEHAVIOUR_SEEDS:
        raise CaseSchemaError("seed", f"must be one of {sorted(BEHAVIOUR_SEEDS)}")
    undecided = case.get("undecided", [])
    if (not isinstance(undecided, list)
            or not all(isinstance(u, str) and u for u in undecided)):
        raise CaseSchemaError("undecided", "must be an array of non-empty strings")
    events = case["events"]
    prev_t = None
    for i, ev in enumerate(events):
        prev_t = _validate_behaviour_event(ev, i, prev_t)
    stamps = [ev.get("t_ms") for ev in events if ev.get("t_ms") is not None]
    if stamps and min(stamps) != 0:
        raise CaseSchemaError("events", "the clock must be anchored at t_ms=0")
    expect = case["expect"]
    if not isinstance(expect, dict):
        raise CaseSchemaError("expect", "must be an object")
    target = expect.get("must_precede_row")
    if target is not None and target >= len(events):
        raise CaseSchemaError("expect.must_precede_row",
                              f"must be < {len(events)} rows")


def validate_case(case):
    """Validate a loaded case file; returns the case. Raises CaseSchemaError."""
    if not isinstance(case, dict):
        raise CaseSchemaError("case", "must be a JSON object")
    case_class = case.get("class")
    _reject_unknown(case, _BEHAVIOUR_TOP_KEYS if case_class == BEHAVIOUR_CLASS
                    else _TOP_KEYS, "case")
    version = case.get("schema_version")
    if isinstance(version, bool) or version != CASE_SCHEMA_VERSION:
        raise CaseSchemaError(
            "schema_version", f"must be {CASE_SCHEMA_VERSION}, not {version!r}")
    _require_str(case.get("case_id"), "case_id")
    date = case.get("incident_date")
    _require_str(date, "incident_date")
    try:
        time.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise CaseSchemaError("incident_date",
                              f"must be YYYY-MM-DD, not {date!r}")
    if case_class not in ALL_CLASSES:
        raise CaseSchemaError(
            "class",
            f"must be one of {sorted(ALL_CLASSES)}, not {case_class!r}")
    _require_str(case.get("source_note"), "source_note")
    _validate_dispatch(case.get("dispatch"))
    events = case.get("events")
    if not isinstance(events, list) or not events:
        raise CaseSchemaError("events", "must be a non-empty array")
    if case_class == BEHAVIOUR_CLASS:
        if not isinstance(case.get("expect"), dict):
            raise CaseSchemaError("expect", "must be an object")
        _validate_behaviour_case(case)
        _validate_expect(case["expect"], case_class)
        return case
    prev_t = None
    for i, ev in enumerate(events):
        prev_t = _validate_event(ev, i, prev_t)
    first = events[0]
    if first.get("type") != "dispatch_open" or first.get("t") != 0:
        raise CaseSchemaError("events[0]", "must be dispatch_open at t=0")
    _validate_expect(case.get("expect"), case_class)
    return case
