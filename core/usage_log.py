#!/usr/bin/env python3
"""usage_log — usage the host reported, recorded as reported (GOV-5).

One rule: **a missing reading is UNKNOWN, never 0.** The `usage` table (frozen,
`core/state_schema.py`) encodes it too: an `unknown` row cannot carry a number
or a time, and a `reported` row carries at least one number and its time.

  * `record(scope, ...)` with at least one number (or a credit) writes a
    `reported` row: the numbers as integers of this connection, `reported_at`
    from the clock or the caller, `observed = 1`.
  * `record_missing(scope, reason, ...)` — and `record()` with no number at all —
    writes an `unknown` row: every number NULL, `reported_at` NULL,
    `observed = 0`, and the reason in `source`. There is no path on which an
    absent reading becomes a zero, and a later report adds a row rather than
    turning the earlier UNKNOWN into one.
  * A number that is not a whole, non-negative integer, a credit that is not a
    non-negative decimal, a time that is not the one UTC shape, and a scope that
    is empty are refused (`request_invalid` / `argument_missing`). `"unknown"` in
    a numeric field is refused: it would read as a value.
  * **A report key cannot be stored.** The frozen `usage` table has no column
    for the host's report key (session, turn or request id) and none for "this
    row corrects that one", so `record(report_key=...)` refuses and names the
    missing columns (the wish is in the lane report). Until a later migration
    adds them, the same report can be written twice and a caller's sum can count
    it twice; `total(scope)` says how many rows it summed and how many are
    UNKNOWN, so a reader is never given a silent zero.
  * Reading a row that does not exist is `usage_unknown`, not an empty answer.
  * The store is `state_schema.open_control`'s; `usage` is required at
    construction, so a store of another shape refuses rather than reading as "no
    usage". A busy store is `lock_held` (retryable), and a write returns only
    after COMMIT.

Plan 5.1 R076/SoT I11 (GOV-5). Stdlib only, Python 3.10.
"""
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "UsageLog"

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TIME_EXAMPLE = "2030-01-01T00:00:00Z"

UNKNOWN_SOURCE = "no reading was reported"
MAX_INT = 2 ** 63 - 1

# The columns the frozen table would need for the report-key rule.
MISSING_KEY_COLUMNS = ("report_key", "corrects_usage_id")


class UsageTotal(NamedTuple):
    scope: str
    input_tokens: int
    output_tokens: int
    rows: int
    reported_rows: int
    unknown_rows: int
    input_unknown: int
    output_unknown: int
    credit_unknown: int
    keyed_rows: int

    def as_dict(self):
        return self._asdict()

_COLUMNS = ("id", "scope", "session_id", "lane", "model", "route",
            "input_tokens", "output_tokens", "credit_remaining", "usage_state",
            "reported_at", "source", "observed")


def wall_clock():
    """The wall clock in the one shape this module stores (UTC, `Z`)."""
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


class UsageRecord(NamedTuple):
    usage_id: str
    scope: str
    session_id: Optional[str]
    lane: Optional[str]
    model: Optional[str]
    route: Optional[str]
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    credit_remaining: Optional[str]
    usage_state: str
    reported_at: Optional[str]
    source: Optional[str]
    observed: int

    def as_dict(self):
        return self._asdict()


def _number(value, call, what):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"{what} is a whole number or None, not {type(value).__name__}")
    if value < 0:
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   f"{what} is not negative ({value})")
    if value > MAX_INT:
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"{what} is at most {MAX_INT}, not {value}")
    return value


def _text(value, call, what, required=False):
    if value is None:
        if required:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       f"{what} is required")
        return None
    if not isinstance(value, str):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"{what} is a string or None, not {type(value).__name__}")
    if not value.strip():
        if required:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       f"{what} is empty")
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   f"{what} is empty")
    return value


def _credit(value, call):
    """A reported credit as text: non-negative decimal, or None (unreported)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   "a credit is text or a number")
    text = str(value).strip()
    if not text:
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   "a credit is not empty text")
    if text.startswith("-") or any(character not in "0123456789."
                                   for character in text) \
            or text.count(".") > 1 or text == ".":
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"the credit {value!r} is not a non-negative decimal; an "
            f"unreported credit is None, not text")
    return text


def _time(value, call):
    if not isinstance(value, str):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"the time {value!r} is not {TIME_EXAMPLE} (UTC, one shape)")
    try:
        datetime.strptime(value, TIME_FORMAT)
    except (TypeError, ValueError):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"the time {value!r} is not {TIME_EXAMPLE} (UTC, one shape); it is "
            f"not read as a time") from None
    return value


class UsageLog:
    """The `usage` table: one row per report, and UNKNOWN as a state."""

    def __init__(self, path, create=False, clock=None, busy_timeout_ms=None):
        self.path = Path(path)
        self._clock = clock or wall_clock
        try:
            self._conn = schema.open_control(self.path, create=create)
        except __import__("sqlite3").Error as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.SCHEMA_REFUSED,
                f"the store cannot be opened ({type(exc).__name__}: {exc}); "
                f"nothing was changed") from None
        try:
            schema.require_tables(self._conn,
                                  schema.REQUIRED_TABLES["gov-5"])
            if busy_timeout_ms is not None:
                self._conn.execute(
                    f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        except Exception:
            self._conn.close()
            self._conn = None
            raise

    def close(self):
        """Close the connection; a closed log refuses every call."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require_open(self, call):
        if self._conn is None:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_INVALID,
                                       "the log is closed")

    @staticmethod
    def _operational(call, exc):
        """Every sqlite3 failure is a documented refusal, never a raw error."""
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.LOCK_HELD,
                "the store is busy; the call changed nothing and can be "
                f"retried ({exc})")
        return ifc.InterfaceRefused(
            INTERFACE, call, ifc.SCHEMA_REFUSED,
            f"the store cannot be used ({type(exc).__name__}: {exc}); nothing "
            f"was changed")

    def _execute(self, conn, call, sql, params=()):
        try:
            return conn.execute(sql, params)
        except __import__("sqlite3").Error as exc:
            raise self._operational(call, exc) from None

    def _query(self, call, sql, params=()):
        self._require_open(call)
        return self._execute(self._conn, call, sql, params)

    @contextmanager
    def _writing(self, call):
        """One short transaction; success is returned only after COMMIT."""
        self._require_open(call)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise self._operational(call, exc) from None
        try:
            yield self._conn
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            try:
                self._conn.execute("COMMIT")
            except sqlite3.Error as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise self._operational(call, exc) from None

    # -- writing ----------------------------------------------------------
    def record(self, scope, session_id=None, lane=None, model=None, route=None,
               input_tokens=None, output_tokens=None, credit_remaining=None,
               reported_at=None, source=None, report_key=None, corrects=None):
        """Store one usage row: reported when a number is given, else UNKNOWN.

        A call with no number and no credit writes the same row
        `record_missing` writes, with `source or "no reading was reported"`.
        `report_key` and `corrects` name the rule the table cannot store yet:
        there is no column for them, so they are refused rather than dropped
        (see the module docstring).
        """
        self._require_open("record")
        if report_key is not None or corrects is not None:
            raise ifc.InterfaceRefused(
                INTERFACE, "record", ifc.REQUEST_INVALID,
                f"the frozen usage table has no column for {list(MISSING_KEY_COLUMNS)}"
                f"; a keyed report cannot be deduplicated and is refused, not "
                f"stored without its key")
        scope = _text(scope, "record", "a scope", required=True)
        session_id = _text(session_id, "record", "a session")
        lane = _text(lane, "record", "a lane")
        model = _text(model, "record", "a model")
        route = _text(route, "record", "a route")
        source = _text(source, "record", "a source")
        tokens_in = _number(input_tokens, "record", "input_tokens")
        tokens_out = _number(output_tokens, "record", "output_tokens")
        credit = _credit(credit_remaining, "record")
        if tokens_in is None and tokens_out is None and credit is None:
            return self._write(scope, session_id, lane, model, route, None,
                               None, None, "unknown", None,
                               source or UNKNOWN_SOURCE, 0, "record")
        stamp = self._now(reported_at, "record")
        return self._write(scope, session_id, lane, model, route, tokens_in,
                           tokens_out, credit, "reported", stamp,
                           source or "reported by the host", 1, "record")

    def record_missing(self, scope, reason, session_id=None, lane=None,
                       model=None, route=None, source=None):
        """Store an UNKNOWN row: no number, no time, `observed = 0`."""
        self._require_open("record_missing")
        scope = _text(scope, "record_missing", "a scope", required=True)
        reason = _text(reason, "record_missing", "a reason", required=True)
        if source is not None:
            reason = reason + ": " + _text(source, "record_missing", "a source")
        session_id = _text(session_id, "record_missing", "a session")
        lane = _text(lane, "record_missing", "a lane")
        model = _text(model, "record_missing", "a model")
        route = _text(route, "record_missing", "a route")
        return self._write(scope, session_id, lane, model, route, None, None,
                           None, "unknown", None, reason, 0, "record_missing")

    def _now(self, value, call):
        return _time(value, call) if value is not None else _time(
            str(self._clock()), call)

    def _write(self, scope, session_id, lane, model, route, tokens_in,
               tokens_out, credit, state, reported_at, source, observed, call):
        usage_id = "usage-" + uuid.uuid4().hex
        with self._writing(call) as conn:
            self._execute(
                conn, call,
                "INSERT INTO usage(id, scope, session_id, lane, model, route, "
                "input_tokens, output_tokens, credit_remaining, usage_state, "
                "reported_at, source, observed) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (usage_id, scope, session_id, lane, model, route, tokens_in,
                 tokens_out, credit, state, reported_at, source, observed))
        return self.read(usage_id)

    # -- reading ----------------------------------------------------------
    def read(self, usage_id):
        """One row; `usage_unknown` when it does not exist."""
        self._require_open("read")
        if not usage_id:
            raise ifc.InterfaceRefused(INTERFACE, "read", ifc.ARGUMENT_MISSING,
                                       "a usage id is required")
        row = self._query("read", "SELECT * FROM usage WHERE id=?",
                          (usage_id,)).fetchone()
        if row is None:
            raise ifc.InterfaceRefused(INTERFACE, "read", ifc.USAGE_UNKNOWN,
                                       f"{usage_id!r} is not a usage row")
        return UsageRecord(row["id"], row["scope"], row["session_id"],
                           row["lane"], row["model"], row["route"],
                           row["input_tokens"], row["output_tokens"],
                           row["credit_remaining"], row["usage_state"],
                           row["reported_at"], row["source"], row["observed"])

    def for_scope(self, scope):
        """The rows of one scope, in report order; [] is legitimate."""
        self._require_open("for_scope")
        scope = _text(scope, "for_scope", "a scope", required=True)
        rows = self._query(
            "for_scope", "SELECT * FROM usage WHERE scope=? "
            "ORDER BY reported_at, id", (scope,)).fetchall()
        return [UsageRecord(row["id"], row["scope"], row["session_id"],
                            row["lane"], row["model"], row["route"],
                            row["input_tokens"], row["output_tokens"],
                            row["credit_remaining"], row["usage_state"],
                            row["reported_at"], row["source"], row["observed"])
                for row in rows]

    def total(self, scope):
        """The scope's numbers, with the rows that carry none counted.

        A NULL is never added as 0 without being counted: `unknown_rows` counts
        the UNKNOWN rows and `input_unknown` / `output_unknown` /
        `credit_unknown` count each column separately (a row reporting only
        output leaves input unknown). `keyed_rows` is 0 because the table has no
        key column, so the same report can be in the sum twice (documented, not
        hidden).
        """
        rows = self.for_scope(scope)
        tokens_in = sum(row.input_tokens or 0 for row in rows
                        if row.usage_state == "reported")
        tokens_out = sum(row.output_tokens or 0 for row in rows
                         if row.usage_state == "reported")
        reported = [row for row in rows if row.usage_state == "reported"]
        return UsageTotal(
            scope, tokens_in, tokens_out, len(rows), len(reported),
            len(rows) - len(reported),
            sum(1 for row in rows if row.input_tokens is None),
            sum(1 for row in rows if row.output_tokens is None),
            sum(1 for row in rows if row.credit_remaining is None), 0)
