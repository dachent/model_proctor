#!/usr/bin/env python3
"""views — status, ETA and the tracker view, from what the stores say.

Three readers, one rule: **a source that cannot be read is said to be
unreadable**. Not empty, not zero, not fine. The status renderer takes the
governor's snapshot (`core/state_service.read_snapshot`) and, for each source it
names, prints the value with the time it was read; a missing, half-written,
future-dated or old reading is `UNREADABLE` or `STALE` and says which. The ETA
is shown only from a measured cycle-time basis, and a shown ETA carries that
basis and its error against the actual finish. The tracker view puts the ledger
state beside the tracker state and flags the ticket that differs; the board
shows the ledger state, because the ledger is what the harness itself wrote.

| reader | input | never |
|---|---|---|
| `status` | the snapshot, when it was read | never "healthy" on a stale snapshot |
| `eta` | measured cycle times | never a number with no basis |
| `tracker_view` | ledger rows and tracker rows | never a divergent ticket unmarked |

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/views.py status --state <state-root>
  python packages/arguspilot/views.py tracker --ledger <rows.json> --tracker <rows.json>
  python packages/arguspilot/views.py eta --cycles <cycles.json> --remaining 3
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import state_service  # noqa: E402

INTERFACE = "Views"
CONTROLS = ("ctl-s9-eta-basis",)
SCHEMA = "bvh.views/1"
UNREADABLE = "UNREADABLE"
STALE = "STALE"
OK = "OK"
#: name, label, staleness bound in seconds (None: a count, not a reading).
SOURCES = (
    ("last_tick", "last completed tick", 60),
    ("restriction_read", "last restriction read", 900),
    ("tracker_read", "last tracker read", 120),
    ("backup", "last backup", 90000),
    ("spool_oldest", "oldest spool request", 300),
    ("wal_bytes", "WAL bytes", None),
    ("governor_restarts", "governor restarts", None),
    ("code_host_requests", "code-host requests (last hour)", 3600),
    ("code_host_429", "code-host 429 replies (last hour)", 3600),
    ("outcome_unknown", "open OUTCOME_UNKNOWN rows", None),
    ("usage", "usage as reported", 3600),
)
COLON_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")


class ViewRefused(RuntimeError):
    """One typed refusal; `code` names the rule that refused."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _time(text):
    if not isinstance(text, str) or not COLON_TIME.match(text.strip()):
        return None
    try:
        value = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.astimezone()
    return value


def _now(value=None):
    if value is None:
        return datetime.now().astimezone()
    if isinstance(value, datetime):
        return value if value.tzinfo else value.astimezone()
    parsed = _time(value)
    if parsed is None:
        raise ViewRefused("status", "view_shape", "now is not a time")
    return parsed


def _reading(raw, bound, now):
    """One source's row. Every wrong shape is named, never shown as fine."""
    if raw is None:
        return {"state": UNREADABLE, "why": "not in the snapshot", "value": None}
    at, value = raw, raw
    if isinstance(raw, dict):
        at, value = raw.get("at"), raw.get("value")
        if value is None and "value" not in raw:
            return {"state": UNREADABLE, "why": "no value", "value": None}
        if at is None:
            return {"state": UNREADABLE, "why": "no read time", "value": None}
    if bound is None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"state": UNREADABLE, "why": "not a number",
                    "value": None}
        return {"state": OK, "value": value, "age": None, "at": None}
    if isinstance(value, (dict, list)):
        return {"state": UNREADABLE, "why": "not a reading", "value": None}
    stamp = _time(at)
    if stamp is None:
        return {"state": UNREADABLE, "why": "timestamp is half-written",
                "value": None}
    age = (now - stamp).total_seconds()
    if age < 0:
        return {"state": UNREADABLE, "why": "future-dated", "value": None,
                "at": at}
    state = STALE if bound is not None and age > bound else OK
    why = "older than %ds" % bound if state == STALE else None
    return {"state": state, "value": value, "age": age, "at": at, "why": why}


def status(state_root, now=None):
    """Every named source with its reading, from the governor's snapshot."""
    reference = _now(now)
    snapshot = state_service.read_snapshot(
        state_root, now=reference.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S"))
    rows = []
    payload = snapshot.payload if isinstance(snapshot.payload, dict) else {}
    for name, label, bound in SOURCES:
        row = _reading(payload.get(name), bound, reference)
        row.update({"name": name, "label": label})
        rows.append(row)
    return {"schema": SCHEMA, "tick": snapshot.tick, "tick_at": snapshot.tick_at,
            "snapshot": {"stale": bool(snapshot.stale),
                         "reason": snapshot.reason},
            "rows": rows}


def render_status(answer):
    """The status text. A stale or missing snapshot is never printed healthy."""
    if not isinstance(answer, dict) or not isinstance(answer.get("rows"), list):
        raise ViewRefused("render", "view_shape", "not a status answer")
    snap = answer.get("snapshot") or {}
    lines = []
    if snap.get("stale"):
        lines.append("SNAPSHOT: %s (%s); every reading below is as old as the "
                     "snapshot" % (STALE, snap.get("reason") or "stale"))
    else:
        lines.append("SNAPSHOT: %s tick %s at %s"
                     % (OK, answer.get("tick"), answer.get("tick_at")))
    for row in answer["rows"]:
        if row["state"] == UNREADABLE:
            lines.append("%s: %s (%s)" % (row["label"], UNREADABLE,
                                          row.get("why") or "unreadable"))
            continue
        if row["state"] == STALE:
            lines.append("%s: %s %s (%s, read %s)"
                         % (row["label"], STALE, row.get("value"),
                            row.get("why"), row.get("at")))
            continue
        if row.get("age") is None:
            lines.append("%s: %s" % (row["label"], row.get("value")))
        else:
            lines.append("%s: %s (read %s, age %ds)"
                         % (row["label"], row.get("value"), row.get("at"),
                            int(row["age"])))
    return "\n".join(lines) + "\n"


def _cycles(rows):
    good, named = [], []
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise ViewRefused("eta", "view_shape", "cycles is a list")
    for index, row in enumerate(rows, 1):
        value = row.get("seconds") if isinstance(row, dict) else row
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            named.append({"index": index, "why": "not a number"})
            continue
        if value <= 0:
            named.append({"index": index, "why": "not a positive duration"})
            continue
        good.append(float(value))
    return good, named


def eta(cycles, remaining, now=None):
    """An ETA only from measured cycles; a shown ETA carries basis and error."""
    if isinstance(remaining, bool) or not isinstance(remaining, int) \
            or remaining < 0:
        raise ViewRefused("eta", "view_shape",
                          "remaining is a whole number of steps")
    good, named = _cycles(cycles)
    if not good:
        return {"schema": SCHEMA, "shown": False,
                "reason": "no measured cycle-time basis", "named": named,
                "remaining": remaining}
    reference = _now(now)
    basis = {"n": len(good), "median_seconds": statistics.median(good),
             "min_seconds": min(good), "max_seconds": max(good)}
    seconds = basis["median_seconds"] * remaining
    finish = reference.timestamp() + seconds
    return {"schema": SCHEMA, "shown": True, "basis": basis,
            "remaining": remaining, "estimate_seconds": seconds,
            "eta": datetime.fromtimestamp(finish, timezone.utc).isoformat(),
            "named": named, "error": None}


def eta_error(answer, actual_seconds):
    """The shown ETA's error against the actual finish; not measured without one."""
    if not answer.get("shown"):
        return {"measured": False, "why": "no ETA was shown"}
    if isinstance(actual_seconds, bool) or not isinstance(
            actual_seconds, (int, float)) or actual_seconds < 0:
        return {"measured": False, "why": "the actual finish is unreadable"}
    error = answer["estimate_seconds"] - float(actual_seconds)
    percent = (error / float(actual_seconds) * 100) if actual_seconds else None
    return {"measured": True, "error_seconds": error, "error_percent": percent,
            "basis": answer["basis"]}


def render_eta(answer, actual_seconds=None):
    if not isinstance(answer, dict):
        raise ViewRefused("render", "view_shape", "not an ETA answer")
    if not answer.get("shown"):
        return "ETA: not shown (%s)\n" % (answer.get("reason") or "no basis")
    basis = answer["basis"]
    text = ("ETA: %s (%d remaining; basis %d measured cycle(s), median %ss, "
            "range %ss-%ss)"
            % (answer["eta"], answer["remaining"], basis["n"],
               _short(basis["median_seconds"]), _short(basis["min_seconds"]),
               _short(basis["max_seconds"])))
    if actual_seconds is not None:
        error = eta_error(answer, actual_seconds)
        if error["measured"]:
            text += "; error %ss against the actual finish" % _short(
                error["error_seconds"])
        else:
            text += "; error not measured (%s)" % error["why"]
    else:
        text += "; error not measured (the actual finish is not read yet)"
    return text + "\n"


def _short(value):
    return ("%.1f" % value).rstrip("0").rstrip(".")


def tracker_view(ledger_rows, tracker_rows):
    """Ledger state beside tracker state; a ticket that differs is flagged."""
    if not isinstance(ledger_rows, list) or not isinstance(tracker_rows, list):
        raise ViewRefused("tracker", "view_shape",
                          "ledger and tracker rows are lists")
    ledger = {}
    for row in ledger_rows:
        if not isinstance(row, dict) or not isinstance(row.get("ticket"), str):
            raise ViewRefused("tracker", "view_shape",
                              "a ledger row is {ticket, state}")
        ledger[row["ticket"]] = row.get("state")
    tracker = {}
    for row in tracker_rows:
        if not isinstance(row, dict) or not isinstance(row.get("ticket"), str):
            raise ViewRefused("tracker", "view_shape",
                              "a tracker row is {ticket, state}")
        tracker[row["ticket"]] = row.get("state")
    entries = []
    for ticket in sorted(set(ledger) | set(tracker)):
        board = ledger.get(ticket)
        seen = tracker.get(ticket)
        if board is None:
            state, divergent = "no ledger row", True
        elif seen is None:
            state, divergent = seen, True
        elif not isinstance(seen, str) or not seen:
            state, divergent = "unreadable", True
        elif seen != board:
            state, divergent = seen, True
        else:
            state, divergent = seen, False
        entries.append({"ticket": ticket, "ledger": board, "tracker": state,
                        "divergent": divergent})
    return {"schema": SCHEMA, "entries": entries,
            "divergent": [one["ticket"] for one in entries if one["divergent"]]}


def render_tracker(answer):
    if not isinstance(answer, dict) or not isinstance(answer.get("entries"), list):
        raise ViewRefused("render", "view_shape", "not a tracker answer")
    lines = ["TRACKER VIEW (the board shows the ledger state)"]
    for one in answer["entries"]:
        if one["divergent"]:
            lines.append("%s: ledger=%s tracker=%s DIVERGENT"
                         % (one["ticket"], one["ledger"], one["tracker"]))
        else:
            lines.append("%s: ledger=%s tracker=%s"
                         % (one["ticket"], one["ledger"], one["tracker"]))
    return "\n".join(lines) + "\n"


def lane_view(governor=None, configured=None):
    """S7a's lane view when its module is present; otherwise a named absence."""
    if governor is None:
        return {"shown": False, "why": "no governor in this tree (S7a)"}
    try:
        import gov.lane_view as lane_view_module            # noqa: F401
    except ImportError:
        return {"shown": False, "why": "gov.lane_view is not importable"}
    views = lane_view_module.read(governor, configured)
    return {"shown": True,
            "lanes": [view.as_dict() if hasattr(view, "as_dict") else view
                      for view in views]}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="views")
    sub = parser.add_subparsers(dest="verb", required=True)
    status_parser = sub.add_parser("status")
    status_parser.add_argument("--state", required=True)
    status_parser.add_argument("--now")
    tracker = sub.add_parser("tracker")
    tracker.add_argument("--ledger", required=True)
    tracker.add_argument("--tracker", required=True)
    eta_parser = sub.add_parser("eta")
    eta_parser.add_argument("--cycles", required=True)
    eta_parser.add_argument("--remaining", type=int, required=True)
    eta_parser.add_argument("--actual", type=float)
    args = parser.parse_args(argv)
    try:
        if args.verb == "status":
            print(render_status(status(args.state, args.now)), end="")
        elif args.verb == "tracker":
            ledger = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
            rows = json.loads(Path(args.tracker).read_text(encoding="utf-8"))
            print(render_tracker(tracker_view(ledger, rows)), end="")
        else:
            cycles = json.loads(Path(args.cycles).read_text(encoding="utf-8"))
            answer = eta(cycles, args.remaining)
            print(render_eta(answer, args.actual), end="")
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "view_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)},
                         sort_keys=True))
        return 1
    except ViewRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
