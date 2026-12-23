#!/usr/bin/env python3
"""usage_log — usage the host reported, recorded as reported (GOV-5).

One rule: **a missing reading is UNKNOWN, never 0.** The `usage` table (schema 2)
encodes it too: an `unknown` row cannot carry a number or a time, and a
`reported` row carries at least one number and its time.

  * `record(scope, ...)` with at least one number (or a credit) writes a
    `reported` row: the numbers as integers of this connection, `reported_at`
    from the clock or the caller, `observed = 1`.
  * `record_missing(scope, reason, ...)` — and `record()` with no number at all —
    writes an `unknown` row: every number NULL, `reported_at` NULL,
    `observed = 0`, and the reason in `source`. There is no path on which an
    absent reading becomes a zero, and a later report adds a row rather than
    turning the earlier UNKNOWN into one.
  * **A report key** (`report_key`) makes a report idempotent per scope: the same
    scope, key and measurement again returns the stored row and writes nothing
    (a repeated report is normal); the same key with other numbers is
    `duplicate_event`, naming the stored row.
  * **A correction** (`corrects`) names an existing row of the same scope that is
    not already corrected; a missing row or one of another scope is
    `argument_missing`, a second correction of one row is `duplicate_event`.
    Corrections chain (a correction may itself be corrected). The table stays
    append-only: a usage row is a measurement and is never edited.
  * A number that is not a whole, non-negative integer, a credit that is not a
    non-negative decimal, a time that is not the one UTC shape, and a scope that
    is empty are refused (`request_invalid` / `argument_missing`).
  * Reading a row that does not exist is `usage_unknown`, not an empty answer.
  * **The totals** count the live rows only: a corrected row does not count and
    its correction does, a chain counts the last one only, and the total says how
    many rows were left out because they were corrected.
  * The store is `state_schema.open_control`'s; `usage` is required at
    construction, so a store of another shape refuses rather than reading as "no
    usage". A store of schema version 1 is refused by the schema module as
    `upgrade_required` (migrate a copy and switch after a completed tick). A busy
    store is `lock_held` (retryable), every sqlite3 failure is a documented
    refusal, and a write returns only after COMMIT.

Plan 5.1 R076/SoT I11 (GOV-5); S2-P06-B. Stdlib only, Python 3.10.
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

# `record.report_key` / `record.corrects` compare a stored row with a new report
# on these fields: the measurement, never the descriptive columns.
_MEASUREMENT = ("usage_state", "input_tokens", "output_tokens",
                "credit_remaining", "corrects_usage_id")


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
    report_key: Optional[str]
    corrects_usage_id: Optional[str]

    def as_dict(self):
        return self._asdict()


class UsageTotal(NamedTuple):
    scope: str
    input_tokens: int
    output_tokens: int
    rows: int
    counted_rows: int
    corrected_rows: int
    reported_rows: int
    unknown_rows: int
    input_unknown: int
    output_unknown: int
    credit_unknown: int
    keyed_rows: int

    def as_dict(self):
        return self._asdict()


def wall_clock():
    """The wall clock in the one shape this module stores (UTC, `Z`)."""
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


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
        except sqlite3.Error as exc:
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
        except sqlite3.Error as exc:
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

        `report_key` makes the report idempotent per scope (same key and
        measurement returns the stored row; same key and other numbers is
        `duplicate_event` naming it). `corrects` names the row this one
        corrects: same scope, not already corrected (`argument_missing` /
        `duplicate_event` with the row named).
        """
        self._require_open("record")
        scope = _text(scope, "record", "a scope", required=True)
        session_id = _text(session_id, "record", "a session")
        lane = _text(lane, "record", "a lane")
        model = _text(model, "record", "a model")
        route = _text(route, "record", "a route")
        source = _text(source, "record", "a source")
        report_key = _text(report_key, "record", "a report key")
        corrects = _text(corrects, "record", "a corrected row")
        tokens_in = _number(input_tokens, "record", "input_tokens")
        tokens_out = _number(output_tokens, "record", "output_tokens")
        credit = _credit(credit_remaining, "record")
        if tokens_in is None and tokens_out is None and credit is None:
            state, stamp, observed = "unknown", None, 0
            source = source or UNKNOWN_SOURCE
        else:
            state, stamp, observed = "reported", self._now(reported_at,
                                                          "record"), 1
            source = source or "reported by the host"
        return self._write(scope, session_id, lane, model, route, tokens_in,
                           tokens_out, credit, state, stamp, source, observed,
                           report_key, corrects)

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
                           None, "unknown", None, reason, 0, None, None)

    def _now(self, value, call):
        return _time(value, call) if value is not None else _time(
            str(self._clock()), call)

    @staticmethod
    def _content(state, tokens_in, tokens_out, credit, corrects):
        return (state, tokens_in, tokens_out, credit, corrects)

    def _write(self, scope, session_id, lane, model, route, tokens_in,
               tokens_out, credit, state, reported_at, source, observed,
               report_key, corrects):
        call = "record"
        content = self._content(state, tokens_in, tokens_out, credit, corrects)
        with self._writing(call) as conn:
            if report_key is not None:
                stored = self._execute(
                    conn, call,
                    "SELECT * FROM usage WHERE scope=? AND report_key=?",
                    (scope, report_key)).fetchone()
                if stored is not None:
                    if self._same_content(stored, content):
                        return self._row(stored)
                    raise ifc.InterfaceRefused(
                        INTERFACE, call, ifc.DUPLICATE_EVENT,
                        f"the report key {report_key!r} in scope {scope!r} is "
                        f"already stored as {stored['id']} with other numbers")
            if corrects is not None:
                target = self._execute(
                    conn, call, "SELECT * FROM usage WHERE id=?",
                    (corrects,)).fetchone()
                if target is None:
                    raise ifc.InterfaceRefused(
                        INTERFACE, call, ifc.ARGUMENT_MISSING,
                        f"no usage row {corrects!r} to correct")
                if target["scope"] != scope:
                    raise ifc.InterfaceRefused(
                        INTERFACE, call, ifc.ARGUMENT_MISSING,
                        f"the row {corrects!r} belongs to scope "
                        f"{target['scope']!r}, not {scope!r}")
                second = self._execute(
                    conn, call,
                    "SELECT id FROM usage WHERE corrects_usage_id=?",
                    (corrects,)).fetchone()
                if second is not None:
                    raise ifc.InterfaceRefused(
                        INTERFACE, call, ifc.DUPLICATE_EVENT,
                        f"the row {corrects!r} is already corrected by "
                        f"{second['id']}")
            usage_id = "usage-" + uuid.uuid4().hex
            try:
                self._execute(
                    conn, call,
                    "INSERT INTO usage(id, scope, session_id, lane, model, "
                    "route, input_tokens, output_tokens, credit_remaining, "
                    "usage_state, reported_at, source, observed, report_key, "
                    "corrects_usage_id) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (usage_id, scope, session_id, lane, model, route,
                     tokens_in, tokens_out, credit, state, reported_at,
                     source, observed, report_key, corrects))
            except sqlite3.IntegrityError as exc:
                return self._conflict(conn, call, exc, scope, report_key,
                                      content)
        return self.read(usage_id)

    def _conflict(self, conn, call, exc, scope, report_key, content):
        """The schema's own guards, mapped; anything else stays a failure."""
        text = str(exc)
        if "usage_key_reused" in text and report_key is not None:
            stored = self._execute(
                conn, call, "SELECT * FROM usage WHERE scope=? AND report_key=?",
                (scope, report_key)).fetchone()
            if stored is not None and self._same_content(stored, content):
                return self._row(stored)
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.DUPLICATE_EVENT,
                f"the report key {report_key!r} in scope {scope!r} is already "
                f"used" + (f" by {stored['id']}" if stored is not None else ""))
        if "usage_correction_missing" in text:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.ARGUMENT_MISSING,
                                       "the corrected row does not exist")
        raise self._operational(call, exc)

    @staticmethod
    def _same_content(row, content):
        return tuple(row[name] for name in _MEASUREMENT) == content

    @staticmethod
    def _row(row):
        return UsageRecord(row["id"], row["scope"], row["session_id"],
                           row["lane"], row["model"], row["route"],
                           row["input_tokens"], row["output_tokens"],
                           row["credit_remaining"], row["usage_state"],
                           row["reported_at"], row["source"], row["observed"],
                           row["report_key"], row["corrects_usage_id"])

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
        return self._row(row)

    def for_scope(self, scope):
        """The rows of one scope, in report order; [] is legitimate."""
        self._require_open("for_scope")
        scope = _text(scope, "for_scope", "a scope", required=True)
        rows = self._query(
            "for_scope", "SELECT * FROM usage WHERE scope=? "
            "ORDER BY reported_at, id", (scope,)).fetchall()
        return [self._row(row) for row in rows]

    def total(self, scope):
        """The scope's live numbers, with every missing value counted.

        A corrected row does not count and its correction does; a chain counts
        the last one only; `corrected_rows` says how many rows were left out
        because they were corrected. A NULL is never added as 0 without being
        counted: `input_unknown` / `output_unknown` / `credit_unknown` count each
        column separately on the counted rows.
        """
        rows = self.for_scope(scope)
        corrected = {row.corrects_usage_id for row in rows
                     if row.corrects_usage_id is not None}
        live = [row for row in rows if row.usage_id not in corrected]
        reported = [row for row in live if row.usage_state == "reported"]
        return UsageTotal(
            scope,
            sum(row.input_tokens or 0 for row in reported),
            sum(row.output_tokens or 0 for row in reported),
            len(rows), len(live), len(rows) - len(live), len(reported),
            len(live) - len(reported),
            sum(1 for row in live if row.input_tokens is None),
            sum(1 for row in live if row.output_tokens is None),
            sum(1 for row in live if row.credit_remaining is None),
            sum(1 for row in live if row.report_key is not None))

