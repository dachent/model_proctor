#!/usr/bin/env python3
"""cap_meter — the dynamic cap and its slot requests (GOV-6, S2 leg).

The governor dispatches against this meter: one decision per tick, computed from
an **injected** reading and the configuration, stored in `cap_decisions`; and
one request path that refuses a start above what the reading allows. The slot
rows belong to `core/lease_store.py` (`slot_leases`); every slot is taken, freed
and reclaimed through that store's public calls.

**The formula (the ruling on GOV-6).** Every term of the plan's formula is
capacity that is **left**, measured with the running agents already in it, and
`0` means "no new starts":

    ram        free RAM            / lane peak (measured at S0, configuration)
    disk       (free - 50 GB)      / 1.5 GB worktree lease
    wt_class   (30 GB - used)      / 1.5 GB          (the caps are quota.py's)
    provider   min(max_in_flight - in_flight,
                   (max_input_tokens - in_tokens) / tokens_per_lane)

`new_starts = min(terms)` is the number of **new starts** this reading allows. It
is never compared with all held slots: those are already inside the reading, and
comparing would count running agents twice. Instead:

  * `pending` = held slots taken after `reading_at - settle_seconds` (default
    300): an agent that may not show in the reading yet. A slot whose `taken_at`
    is missing, unreadable or in the future counts as pending.
  * `used` = the pending slots taken before the reading **plus** every slot row
    taken after it, whatever its state. A request is granted only while
    `used < new_starts`; a slot freed since the reading therefore gives nothing
    back until the next reading, and between two readings no more than
    `new_starts` starts can happen. Two ticks can share one second, so `taken_at`
    alone cannot order a slot against the reading: every start records the
    reading it was taken under on its slot (`note`), and a row in the reading's
    own second counts only when that origin is this reading — a row that names
    an older reading was taken before it, and charging it refused the
    replacement start of a lane lost and restarted inside one second (S3-O19).
  * `cap` (stored in `cap_decisions`) = held slots that are not pending +
    `new_starts`, and 0 when paused. Falling capacity never takes a slot away;
    it only stops new starts.

**Freeing a slot.** The sweep calls `LeaseStore.reclaim_slot`, which owns the
process rows, the descendant walk and the pid-plus-creation-time match.
`liveness(process)` alone would free the slot of a session whose child still
runs. A reclaimed session lease releases the slot only when it **proves this
slot's agent gone** — it is the lease the slot links, or one granted after the
slot was taken; an older one proves nothing (the session was resumed). A slot
whose session lease is only **released** is tried through `reclaim_slot` first.
A slot with **no** session lease, or one whose debt is not proven, stays held
and is reported `unresolved` — the governor looks the session up in the host,
then releases it with `release_slot`. A living or unreadable tree and a slot row
whose end time cannot be parsed each stay **held** and are reported.

**What the walk cannot see** (accepted, plan STO-2/GOV-6 and S7a's): a
grandchild whose root and parent both exited before the walk is invisible (the
Windows snapshot keeps a child's parent id but not a dead middle process). Every
launch must record its children in the lease; the walk is the second line.

**Other rules.** Nothing missing, unreadable or stale raises the cap (no
reading, a bad `at`, older than `max_reading_age_seconds`, in the future,
flagged incomplete, a missing term, a missing configuration key); a paused
decision reports `new_starts = 0` everywhere; `settle_seconds` is at most
86400, and the slot history a request reads is bounded to held rows and rows
taken since the reading's settle window. The reading is re-read **inside** the
transaction that writes the decision. A slot request requires a TTL of at least
one second (0, fractions below 1, negative, NaN and a missing value are refused
by name). Two requests at once are serialised by the meter's own OS lock beside the
store (`<store>.cap-lock`: a mutex, not a lease and not a second store — one
byte, no state, released by the OS when the process dies); a failed lock-file
open or lock waits inside `lock_timeout_seconds`, then refuses `lock_held`. A
back-out that cannot release its own slot retries for a bounded time and then
says that the slot is still held and gives its id. No raw `sqlite3` error
escapes: a busy store is `lock_held`, an unwritable or full store is
`schema_refused` (the frozen `CODES` has no storage code; a wish is in the
report), a number above 2**63-1 is a refused argument.

**Credit:** a negative credit counts as exhausted (0 new starts); a credit that
cannot be parsed (`"nan"` included) closes the provider term; an unreported
credit (NULL) holds nothing.

Times are UTC with `Z` (the lease store's), so one clock drives the meter and
the slots it takes. A refusal is the interface's `InterfaceRefused` with
`cap_exceeded` (`interfaces.CAP_EXCEEDED`), the lane and session named in the
detail.

Stdlib only, Python 3.10.
"""
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import quota  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "CapMeter"

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TIME_EXAMPLE = "2030-01-01T00:00:00Z"

REQUIRED_CONFIG = ("lane_peak_bytes", "provider_max_in_flight",
                   "provider_max_input_tokens", "tokens_per_lane")
OPTIONAL_CONFIG = ("max_reading_age_seconds", "settle_seconds",
                   "lock_timeout_seconds", "busy_timeout_ms")

DEFAULT_MAX_READING_AGE_SECONDS = 60     # two 30 s ticks
DEFAULT_SETTLE_SECONDS = 300             # the ruling's default
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
MAX_INT = 2 ** 63 - 1

READING_COLUMNS = ("free_bytes", "ram_bytes", "wt_bytes", "cache_bytes",
                   "session_bytes", "provider_in_flight",
                   "provider_input_tokens", "provider_credit",
                   "provider_source")

_DECIMAL = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")

# The newest reading **as inserted** (rowid), so a clock in a reading cannot
# reorder readings and a corrupt `at` cannot hide a newer row.
_LATEST = ("SELECT rowid AS seq, * FROM cap_readings "
           "ORDER BY seq DESC LIMIT 1")
# The rows no public LeaseStore call returns: ended slot rows (the no-give-back
# rule counts them) and a session's lease history (held, reclaimed, released).
# `note` carries the origin a start wrote on its slot — the reading it was taken
# under — so a row in the reading's own second can be ordered by fact (S3-O19).
_SLOT_ROWS = ("SELECT id, lane, session_id, taken_at, state, note "
              "FROM slot_leases WHERE state='held' OR taken_at >= ?")
_SESSION_LEASES = ("SELECT id, state, granted_at FROM leases WHERE "
                   "kind='session' AND lower(scope)=lower(?)")


class Decision(NamedTuple):
    decision_id: str
    at: str
    reading_id: Optional[str]
    reading_at: Optional[str]
    cap: int
    new_starts: int
    paused: bool
    reasons: tuple
    terms: dict

    def as_dict(self):
        return {"decision_id": self.decision_id, "at": self.at,
                "reading_id": self.reading_id, "reading_at": self.reading_at,
                "cap": self.cap, "new_starts": self.new_starts,
                "paused": self.paused, "reasons": list(self.reasons),
                "terms": dict(self.terms)}


class Tick(NamedTuple):
    decision: Decision
    reclaimed: tuple       # slot ids freed by reclaim_slot
    released: tuple        # rows freed because the session lease was reclaimed
    held: tuple            # rows still held, with the refusal code
    unresolved: tuple      # slots with no session evidence, for a host look-up

    def as_dict(self):
        return {"decision": self.decision.as_dict(),
                "reclaimed": list(self.reclaimed),
                "released": [dict(row) for row in self.released],
                "held": [dict(row) for row in self.held],
                "unresolved": [dict(row) for row in self.unresolved]}


def wall_clock():
    """The wall clock in the one shape this module stores (UTC, `Z`)."""
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


def _parse_time(value, call):
    try:
        return datetime.strptime(str(value), TIME_FORMAT)
    except (TypeError, ValueError):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"the time {value!r} is not {TIME_EXAMPLE} (UTC, one shape); it is "
            f"not read as a time") from None


def _number(value, call, what):
    """A whole, non-negative number that SQLite can hold, or None."""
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


def _text(value, call, what):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"{what} is a non-empty string or None")
    return value


def _credit_text(value, call):
    """A credit as text: an optional minus and a decimal, or None (unreported).

    A negative credit is accepted and means exhausted at decision time; text
    that is not a decimal (`"nan"`, `"unknown"`) is refused here, and a row that
    holds such text anyway closes the provider term at decision time.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   "a credit is text, not a bool")
    text = str(value).strip()
    if not _DECIMAL.match(text):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"the credit {value!r} is not a decimal; an unreported credit is "
            f"None, not text")
    return text


def _credit_left(text):
    """True when the credit allows starts; False when exhausted/unreadable."""
    if text is None:
        return True                       # unreported: holds nothing
    if not _DECIMAL.match(str(text)):
        return False                      # unparsable closes the term
    return float(text) > 0


class CapMeter:
    """The GOV-6 meter; one control store, one lease store, one decision row."""

    def __init__(self, path, leases, config, clock=None):
        self.path = Path(path)
        self.config = self._config(config)
        self._clock = clock or wall_clock
        self._leases = leases
        other = getattr(leases, "path", None)
        if other is None or Path(other).resolve() != self.path.resolve():
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                f"the lease store {other!r} is not on this store {self.path}; "
                f"a second store would count no slots")
        try:
            self._conn = schema.open_control(self.path, create=False)
        except sqlite3.Error as exc:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.SCHEMA_REFUSED,
                f"the store cannot be opened ({type(exc).__name__}: {exc}); "
                f"nothing was changed") from None
        try:
            schema.require_tables(self._conn,
                                  schema.REQUIRED_TABLES["gov-6"])
            timeout = self.config.get("busy_timeout_ms")
            if timeout is not None:
                self._conn.execute(f"PRAGMA busy_timeout={int(timeout)}")
        except Exception:
            self._conn.close()
            self._conn = None
            raise
        self._lock_fd = None

    @staticmethod
    def _config(config):
        if not isinstance(config, dict):
            raise ifc.InterfaceRefused(INTERFACE, "open", ifc.REQUEST_INVALID,
                                       "the meter's configuration is a mapping")
        table = dict(config)
        unknown = sorted(set(table) - set(REQUIRED_CONFIG)
                         - set(OPTIONAL_CONFIG))
        if unknown:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                f"the configuration has keys this meter does not read: "
                f"{unknown}; a typo must not read as a setting")
        for key in REQUIRED_CONFIG:
            if key not in table:
                raise ifc.InterfaceRefused(
                    INTERFACE, "open", ifc.REQUEST_INVALID,
                    f"the configuration has no {key}; a cap is not computed "
                    f"from an unmeasured term")
            value = table[key]
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value <= 0:
                raise ifc.InterfaceRefused(
                    INTERFACE, "open", ifc.REQUEST_INVALID,
                    f"{key} is a positive whole number, not {value!r}")
        table.setdefault("max_reading_age_seconds",
                         DEFAULT_MAX_READING_AGE_SECONDS)
        table.setdefault("settle_seconds", DEFAULT_SETTLE_SECONDS)
        table.setdefault("lock_timeout_seconds", DEFAULT_LOCK_TIMEOUT_SECONDS)
        age = table["max_reading_age_seconds"]
        if isinstance(age, bool) or not isinstance(age, int) or age <= 0:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                "max_reading_age_seconds is a positive whole number")
        settle = table["settle_seconds"]
        if isinstance(settle, bool) or isinstance(settle, float) \
                and (settle != settle or settle in (float("inf"),
                                                    float("-inf"))) \
                or not isinstance(settle, (int, float)):
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                f"settle_seconds is a number of seconds, not {settle!r}")
        if float(settle) < 0:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                f"settle_seconds is not negative ({settle!r})")
        if float(settle) > 86400:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                f"settle_seconds is at most 86400, not {settle!r}")
        table["settle_seconds"] = int(settle)
        wait = table["lock_timeout_seconds"]
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) \
                or (isinstance(wait, float) and (wait != wait
                                                 or wait in (float("inf"),
                                                             float("-inf")))):
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                f"lock_timeout_seconds is a finite number of seconds, not "
                f"{wait!r}")
        if wait < 0:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                "lock_timeout_seconds is non-negative")
        timeout = table.get("busy_timeout_ms")
        if timeout is not None and (isinstance(timeout, bool)
                                    or not isinstance(timeout, int)
                                    or timeout <= 0):
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                "busy_timeout_ms is a positive whole number of milliseconds")
        return table

    # -- lifecycle --------------------------------------------------------
    def close(self):
        """Close the connection and the mutex; a closed meter refuses."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def _require_open(self, call):
        if self._conn is None:
            raise ifc.InterfaceRefused(INTERFACE, call, ifc.LEASE_INVALID,
                                       "the meter is closed")

    @staticmethod
    def _operational(call, exc):
        """A sqlite3 failure becomes a documented refusal, never a raw error."""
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
        """One statement through the documented-refusal wrapper."""
        try:
            return conn.execute(sql, params)
        except sqlite3.Error as exc:
            raise (self._operational(call, exc) or exc) from None

    def _query(self, call, sql, params=()):
        """One read through the same wrapper; a corrupt store is a refusal."""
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

    @contextmanager
    def _exclusive(self, call):
        """The meter's own mutex (an OS file lock, not a lease).

        Opening the lock file is part of the wait: several processes creating it
        at once, or a transient sharing error, retry until
        `lock_timeout_seconds` and only then refuse `lock_held`. A lock that
        cannot be taken at all refuses the same way — the meter never runs
        unlocked. The one byte carries no state; a lock file another process
        deletes is a same-login limit (plan 3.1), not detected here.
        """
        self._require_open(call)
        deadline = time.monotonic() + float(self.config["lock_timeout_seconds"])
        while self._lock_fd is None:
            try:
                fd = os.open(str(self.path) + ".cap-lock",
                             os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\0")
                except OSError:
                    os.close(fd)
                    raise
                self._lock_fd = fd
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ifc.InterfaceRefused(
                        INTERFACE, call, ifc.LOCK_HELD,
                        f"the meter's lock file cannot be opened ({exc}); "
                        f"nothing was written and the meter will not run "
                        f"unlocked") from None
                time.sleep(0.01)
        while True:
            try:
                os.lseek(self._lock_fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._lock_fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ifc.InterfaceRefused(
                        INTERFACE, call, ifc.LOCK_HELD,
                        "another slot request holds the meter's lock; nothing "
                        f"was written and the call can be retried ({exc})"
                    ) from None
                time.sleep(0.01)
        try:
            yield
        finally:
            try:
                os.lseek(self._lock_fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._lock_fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass

    # -- readings ---------------------------------------------------------
    def _now(self, now, call):
        value = str(now) if now is not None else str(self._clock())
        _parse_time(value, call)
        return value

    def record_reading(self, reading, at=None):
        """Store one injected reading; returns its id."""
        self._require_open("record_reading")
        if not isinstance(reading, dict):
            raise ifc.InterfaceRefused(INTERFACE, "record_reading",
                                       ifc.REQUEST_INVALID,
                                       "a reading is a mapping")
        unknown = sorted(set(reading) - set(READING_COLUMNS))
        if unknown:
            raise ifc.InterfaceRefused(
                INTERFACE, "record_reading", ifc.REQUEST_INVALID,
                f"the reading has fields this table does not: {unknown}")
        values = {}
        for column in READING_COLUMNS:
            value = reading.get(column)
            if column == "provider_credit":
                values[column] = _credit_text(value, "record_reading")
            elif column == "provider_source":
                values[column] = _text(value, "record_reading", column)
            else:
                values[column] = _number(value, "record_reading", column)
        stamp = self._now(at, "record_reading")
        numbers = ("free_bytes", "ram_bytes", "wt_bytes", "cache_bytes",
                   "session_bytes", "provider_in_flight",
                   "provider_input_tokens")
        incomplete = 1 if any(values[name] is None for name in numbers) else 0
        reading_id = "reading-" + uuid.uuid4().hex
        with self._writing("record_reading") as conn:
            self._execute(
                conn, "record_reading",
                "INSERT INTO cap_readings(id, at, free_bytes, ram_bytes, "
                "wt_bytes, cache_bytes, session_bytes, provider_in_flight, "
                "provider_input_tokens, provider_credit, provider_source, "
                "incomplete) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (reading_id, stamp, values["free_bytes"], values["ram_bytes"],
                 values["wt_bytes"], values["cache_bytes"],
                 values["session_bytes"], values["provider_in_flight"],
                 values["provider_input_tokens"], values["provider_credit"],
                 values["provider_source"], incomplete))
        return reading_id

    def reading(self):
        """The newest reading as a dict, or None (no reading was recorded)."""
        self._require_open("reading")
        row = self._latest()
        return None if row is None else dict(row[2])

    def _latest(self):
        """(seq, values, row) for the newest reading, or None."""
        row = self._query("reading", _LATEST).fetchone()
        return None if row is None else (row["seq"], tuple(row), row)

    # -- the decision -----------------------------------------------------
    def decide(self, now=None):
        """Compute and store one decision from the newest reading."""
        self._require_open("decide")
        at = self._now(now, "decide")
        for _attempt in range(3):
            observed = self._latest()
            cap, new_starts, paused, reasons, terms, reading_at = \
                self._compute(observed, at)
            decision_id = "decision-" + uuid.uuid4().hex
            reading_id = None if observed is None else observed[2]["id"]
            written = False
            with self._writing("decide") as conn:
                fresh = self._execute(conn, "decide", _LATEST).fetchone()
                current = None if fresh is None else (fresh["seq"],
                                                      tuple(fresh))
                if current == (None if observed is None else observed[:2]):
                    self._execute(
                        conn, "decide",
                        "INSERT INTO cap_decisions(id, reading_id, at, cap, "
                        "terms, paused, reasons) VALUES(?, ?, ?, ?, ?, ?, ?)",
                        (decision_id, reading_id, at, cap,
                         json.dumps(terms, sort_keys=True, default=str),
                         int(bool(paused)),
                         json.dumps(reasons, sort_keys=True, default=str)))
                    written = True
            if written:
                return Decision(decision_id, at, reading_id, reading_at, cap,
                                new_starts, bool(paused), tuple(reasons),
                                terms)
        raise ifc.InterfaceRefused(
            INTERFACE, "decide", ifc.LOCK_HELD,
            "the newest reading kept changing while the decision was written; "
            "nothing was stored and the call can be retried")

    def _compute(self, observed, at):
        """(cap, new_starts, paused, reasons, terms, reading_at)."""
        config = self.config
        if observed is None:
            return (0, 0, True,
                    [_reason("reading", "reading_missing",
                             "no reading was recorded")],
                    {"cap": 0, "new_starts": 0}, None)
        row = observed[2]
        reading_at = row["at"]
        try:
            then = _parse_time(reading_at, "decide")
        except ifc.InterfaceRefused:
            return (0, 0, True,
                    [_reason("reading", "reading_unreadable",
                             f"the reading's at {reading_at!r} is not a time")],
                    {"cap": 0, "new_starts": 0}, None)
        current = _parse_time(at, "decide")
        age = (current - then).total_seconds()
        if age > config["max_reading_age_seconds"]:
            return (0, 0, True,
                    [_reason("reading", "reading_stale",
                             f"the reading is {int(age)} s old; the limit is "
                             f"{config['max_reading_age_seconds']} s")],
                    {"cap": 0, "new_starts": 0}, None)
        if age < 0:
            return (0, 0, True,
                    [_reason("reading", "reading_from_the_future",
                             f"the reading is {-int(age)} s ahead of the "
                             f"clock")],
                    {"cap": 0, "new_starts": 0}, None)
        if row["incomplete"]:
            return (0, 0, True,
                    [_reason("reading", "reading_incomplete",
                             "the reading is flagged incomplete")],
                    {"cap": 0, "new_starts": 0}, None)

        reasons = []
        terms = {}
        peak = config["lane_peak_bytes"]
        ram = row["ram_bytes"]
        if ram is None:
            reasons.append(_reason("ram", "ram_reading_missing"))
            terms["ram"] = {"slots": 0}
        else:
            terms["ram"] = {"slots": ram // peak, "free_bytes": ram,
                            "lane_peak_bytes": peak}

        free = row["free_bytes"]
        lease = quota.WORKTREE_LEASE_BYTES
        floor = quota.DISK_FLOOR
        if free is None:
            reasons.append(_reason("disk", "disk_reading_missing"))
            terms["disk"] = {"slots": 0}
        else:
            slots = (free - floor) // lease if free > floor else 0
            terms["disk"] = {"slots": slots, "free_bytes": free,
                             "floor": floor, "lease_bytes": lease}

        used = row["wt_bytes"]
        class_cap = quota.CLASS_CAPS["wt"]
        if used is None:
            reasons.append(_reason("wt_class", "wt_reading_missing"))
            terms["wt_class"] = {"slots": 0}
        else:
            terms["wt_class"] = {
                "slots": max(0, (class_cap - used) // lease), "used": used,
                "cap": class_cap, "lease_bytes": lease}

        in_flight = row["provider_in_flight"]
        tokens = row["provider_input_tokens"]
        credit = row["provider_credit"]
        provider = {"in_flight": in_flight,
                    "max_in_flight": config["provider_max_in_flight"],
                    "input_tokens": tokens,
                    "max_input_tokens": config["provider_max_input_tokens"],
                    "tokens_per_lane": config["tokens_per_lane"],
                    "credit": credit}
        if in_flight is None or tokens is None:
            reasons.append(_reason("provider", "provider_reading_missing"))
            provider["slots"] = 0
        elif not _credit_left(credit):
            reasons.append(_reason("provider", "provider_exhausted",
                                   f"the reported credit {credit!r} allows no "
                                   f"start"))
            provider["slots"] = 0
        else:
            requests = max(0, config["provider_max_in_flight"] - in_flight)
            by_tokens = max(
                0, (config["provider_max_input_tokens"] - tokens)
                // config["tokens_per_lane"])
            provider["slots"] = min(requests, by_tokens)
        terms["provider"] = provider

        tick = quota.decide_tick(
            usage={"wt": used, "cache": row["cache_bytes"],
                   "session": row["session_bytes"]},
            free_bytes=free, at=at)
        terms["quota"] = tick.as_dict()
        quota_reasons = [{"term": "quota", "reason": entry.get("term"),
                          "detail": {key: value for key, value in
                                     entry.items() if key != "term"}}
                         for entry in tick.reasons]

        new_starts = min(terms[term]["slots"] for term in
                         ("ram", "disk", "wt_class", "provider"))
        counts = self._slot_counts(reading_at, at, row["id"])
        counts["settle_seconds"] = config["settle_seconds"]
        counts["reading_at"] = reading_at
        terms["slots"] = counts
        paused = bool(reasons) or tick.paused
        reasons.extend(quota_reasons)
        terms["capacity_left"] = new_starts
        if paused:
            new_starts = 0                   # round 3: paused means no start
        cap = 0 if paused else counts["held_not_pending"] + new_starts
        if new_starts == 0 and not reasons:
            reasons.append(_reason("cap", "cap_zero",
                                   "every term allows no new slot"))
        terms["new_starts"] = new_starts
        terms["cap"] = cap
        return cap, new_starts, paused, reasons, terms, reading_at

    def _slot_counts(self, reading_at, now=None, reading_id=None):
        """The counts the grant rule needs, from the slot rows themselves.

        No public `LeaseStore` call returns ended slot rows, and the no-give-back
        rule counts them; this one read is the meter's only direct look at
        `slot_leases` (the store remains the only writer), bounded to the rows
        that can matter: held ones, and those taken since the settle window.

        A row taken in the reading's own second is "since the reading" only when
        it was taken under this reading, or carries no origin at all; a row
        whose note names an older reading was taken before this reading was
        recorded, so it belongs to the interval before it and charging it would
        refuse a replacement start for a start the reading already saw end
        (S3-O19: two ticks in one second).
        """
        reading = _parse_time(reading_at, "count")
        current = _parse_time(now, "count") if now is not None else None
        threshold = reading - timedelta(
            seconds=self.config["settle_seconds"])
        bounded = threshold.strftime(TIME_FORMAT)
        held_not_pending = 0
        pending_old = 0
        held_after = 0
        starts = 0
        for row in self._query("count", _SLOT_ROWS, (bounded,)).fetchall():
            try:
                taken = _parse_time(row["taken_at"], "count")
            except ifc.InterfaceRefused:
                if row["state"] == "held":
                    pending_old += 1          # unreadable: counts as pending
                continue
            if taken > reading or (taken == reading and self._at_the_reading(
                    row, reading_id)):
                if row["state"] == "held":
                    starts += 1               # a held start since the reading
                    held_after += 1
                elif current is None or taken <= current:
                    starts += 1               # an ended start at or before now
                # an ENDED row stamped in the future counts for nothing until
                # the clock reaches it (round 3)
            elif row["state"] == "held" and taken > threshold:
                pending_old += 1
            elif row["state"] == "held":
                held_not_pending += 1
        return {"held_not_pending": held_not_pending,
                "pending": pending_old + held_after,
                "starts_since_reading": starts,
                "used": pending_old + starts}

    # -- slots ------------------------------------------------------------
    def slots(self):
        """The held slots, as the lease store has them; [] is legitimate."""
        self._require_open("slots")
        return self._leases.held_slots()

    @staticmethod
    def _at_the_reading(row, reading_id):
        """A row in the reading's own second: is it since the reading?

        A held start is (it consumes a start now, whatever its origin). An ended
        one is since the reading only when it was taken under this reading, or
        carries no origin; a row that names an older reading was taken before
        this reading was recorded.
        """
        if row["state"] == "held":
            return True
        if reading_id is None:
            return True
        taken_under = _taken_under(row["note"])
        return taken_under is None or taken_under == reading_id

    def _session_rows(self, session_id):
        return self._query("sweep", _SESSION_LEASES,
                           (session_id,)).fetchall()

    def sweep(self, now=None):
        """Try to free every held slot; report what stays and what is unknown.

        * a held session lease: `reclaim_slot` (expiry, liveness, descendants);
        * no held lease but a **reclaimed** one that proves *this* slot's
          agent is gone — the lease the slot links, or one granted after the
          slot was taken: the slot is released with that reason. An older
          reclaimed lease of the same session id proves nothing (the session was
          resumed, and its new slot was released while it lives): the slot is
          `unresolved`;
        * no held or reclaimed lease but a **released** one: `reclaim_slot` is
          tried first (its processes may be dead), and only then is the slot
          `unresolved`;
        * no session lease at all: the slot stays held and is `unresolved` — the
          governor looks the session up in the host, then releases it with
          `release_slot`.
        """
        self._require_open("sweep")
        at = self._now(now, "sweep")
        reclaimed = []
        released = []
        held = []
        unresolved = []
        for slot in self._leases.held_slots():
            rows = self._session_rows(slot.session_id)
            states = {row["state"] for row in rows}
            if "held" in states:
                try:
                    self._leases.reclaim_slot(slot.slot_id)
                except ifc.InterfaceRefused as exc:
                    if exc.code == ifc.LOCK_HELD:
                        raise
                    held.append({"slot_id": slot.slot_id, "reason": exc.code,
                                 "detail": exc.detail})
                else:
                    reclaimed.append(slot.slot_id)
                continue
            if "reclaimed" in states:
                proof = [row for row in rows if row["state"] == "reclaimed"
                         and self._proves_death(slot, row)]
                if proof:
                    try:
                        self._leases.release_slot(slot.slot_id,
                                                  slot.session_id)
                    except ifc.InterfaceRefused as exc:
                        if exc.code == ifc.LOCK_HELD:
                            raise
                        held.append({"slot_id": slot.slot_id,
                                     "reason": exc.code, "detail": exc.detail})
                    else:
                        released.append({"slot_id": slot.slot_id,
                                         "session_id": slot.session_id,
                                         "reason": "session_reclaimed"})
                    continue
                reason = "reclaimed_lease_older_than_slot"
            elif "released" in states:
                try:
                    self._leases.reclaim_slot(slot.slot_id)
                except ifc.InterfaceRefused as exc:
                    if exc.code == ifc.LOCK_HELD:
                        raise
                    reason = "session_lease_released"
                else:
                    reclaimed.append(slot.slot_id)
                    continue
            else:
                reason = "no_session_lease"
            try:
                age = int((_parse_time(at, "sweep")
                           - _parse_time(slot.taken_at, "sweep")
                           ).total_seconds())
            except ifc.InterfaceRefused:
                age = None
            unresolved.append({
                "slot_id": slot.slot_id, "lane": slot.lane,
                "session_id": slot.session_id, "age_seconds": age,
                "reason": reason})
        return reclaimed, released, held, unresolved

    def _proves_death(self, slot, lease_row):
        """A reclaimed lease proves this slot's agent gone only for this slot.

        The lease the slot links does; so does one granted **after** the slot was
        taken. An older reclaimed lease of the same session id proves nothing:
        the session was resumed and its new slot released while it lives.
        """
        try:
            link = self._leases.slot_link(slot.slot_id)
        except ifc.InterfaceRefused:
            link = None
        if link is not None and link == lease_row["id"]:
            return True
        try:
            granted = _parse_time(lease_row["granted_at"], "sweep")
            taken = _parse_time(slot.taken_at, "sweep")
        except ifc.InterfaceRefused:
            return False
        return granted > taken

    def tick(self, now=None):
        """One tick: free what is proven gone, then decide the cap."""
        with self._exclusive("tick"):
            reclaimed, released, held, unresolved = self.sweep(now)
            decision = self.decide(now)
        return Tick(decision, tuple(reclaimed), tuple(released), tuple(held),
                    tuple(unresolved))

    def _ttl(self, value, call):
        """A slot's TTL: required, a finite number of seconds, positive."""
        if value is None:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                "ttl_seconds is required: a slot without an end time can never "
                "be reclaimed")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                f"ttl_seconds is a number of seconds, not {type(value).__name__}")
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                f"ttl_seconds is a finite number, not {value!r}")
        if number < 1:
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                f"ttl_seconds is at least one second, not {value!r}")
        return int(number)

    def _back_out(self, slot, session_id):
        """Release our own slot after a lost race; bounded retries.

        Returns None when it was released, or raises the refusal that says the
        slot is still held and gives its id — never "nothing changed".
        """
        last = None
        for _attempt in range(3):
            try:
                self._leases.release_slot(slot.slot_id, session_id)
                return None
            except ifc.InterfaceRefused as exc:
                last = exc
                time.sleep(0.05)
        raise ifc.InterfaceRefused(
            INTERFACE, "request_slot", ifc.CAP_EXCEEDED,
            f"lane {slot.lane}, session {session_id}: the slot "
            f"{slot.slot_id} is still held: release_slot refused "
            f"({getattr(last, 'code', type(last).__name__)}); the next tick "
            f"reports it and the governor frees it")

    def request_slot(self, lane, session_id, agent=None, ttl_seconds=None,
                     now=None):
        """Take one slot if the reading allows a new start.

        The decision is written first, so a refusal names the reading and the
        terms it used; then `used` is counted against `new_starts`, the slot is
        taken through `LeaseStore.acquire_slot`, and the count is repeated after
        the insert: a request that leaves more starts than the reading allows
        backs out and is refused.
        """
        self._require_open("request_slot")
        ttl = self._ttl(ttl_seconds, "request_slot")
        if not lane or not session_id:
            raise ifc.InterfaceRefused(INTERFACE, "request_slot",
                                       ifc.ARGUMENT_MISSING,
                                       "a slot names its lane and its session")
        with self._exclusive("request_slot"):
            decision = self.decide(now)
            if decision.paused or decision.new_starts <= 0:
                raise ifc.InterfaceRefused(
                    INTERFACE, "request_slot", ifc.CAP_EXCEEDED,
                    f"lane {lane}, session {session_id}: the reading allows no "
                    f"new start (0 of 0): "
                    + json.dumps(list(decision.reasons), sort_keys=True))
            counts = self._slot_counts(decision.reading_at, decision.at,
                                       decision.reading_id)
            if counts["used"] >= decision.new_starts:
                raise ifc.InterfaceRefused(
                    INTERFACE, "request_slot", ifc.CAP_EXCEEDED,
                    f"lane {lane}, session {session_id}: "
                    f"{counts['used']} start(s) of {decision.new_starts} are "
                    f"already used by this reading")
            slot = self._leases.acquire_slot(
                lane, session_id, agent, ttl,
                note=_reading_note(decision.reading_id))
            fresh = self._slot_counts(decision.reading_at, decision.at,
                                      decision.reading_id)
            if fresh["used"] > decision.new_starts:
                self._back_out(slot, session_id)
                raise ifc.InterfaceRefused(
                    INTERFACE, "request_slot", ifc.CAP_EXCEEDED,
                    f"lane {lane}, session {session_id}: {fresh['used']} starts "
                    f"of {decision.new_starts} after the insert; this request "
                    f"released its own slot {slot.slot_id} again")
            return slot


def _reading_note(reading_id):
    """The origin a start writes on its slot: the reading it was taken under."""
    if not reading_id:
        return None
    return json.dumps({"reading": reading_id}, sort_keys=True)


def _taken_under(note):
    """The reading id a slot's note names, or None when it names none."""
    if not note:
        return None
    try:
        value = json.loads(note)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    found = value.get("reading")
    return found if isinstance(found, str) and found else None


def _reason(term, reason, detail=None):
    entry = {"term": term, "reason": reason}
    if detail is not None:
        entry["detail"] = detail
    return entry
