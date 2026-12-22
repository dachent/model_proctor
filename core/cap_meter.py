#!/usr/bin/env python3
"""cap_meter — the dynamic cap and its slot requests (GOV-6, S2 leg).

The governor dispatches against this meter: one decision per tick, computed from
an **injected** reading and the configuration, stored in `cap_decisions`; and
one request path that refuses a slot above the cap it computed. The slot rows
themselves belong to `core/lease_store.py` (`slot_leases`), and every slot is
taken, counted and freed through that store's public calls — this module never
writes a slot row.

The plan's GOV-6 terms (4.3 S2), each a number of slots:

  ram        free RAM          / lane peak (measured at S0, configuration here)
  disk       (free - 50 GB)    / 1.5 GB worktree lease; at or below the floor 0
  wt_class   (30 GB - used)    / 1.5 GB (the caps are `core/quota.py`'s)
  provider   min(max_in_flight - in_flight,
                 (max_input_tokens - input_tokens) / tokens_per_lane);
             a reported credit of 0 is exhausted (0 slots); an unreported
             credit holds nothing (4.3a item 5)

`cap = min(terms)`. `quota.decide_tick` runs every tick (the S1b carried item)
and its reasons are recorded under `terms["quota"]`; ending an over-quota
class's lease is the governor's act (S7a), not this module's.

Rules this module fixes:

  * **Nothing missing, unreadable or stale raises the cap.** No reading, a
    reading whose `at` cannot be parsed, one older than
    `max_reading_age_seconds` (default 60 s, two 30 s ticks), one stamped in the
    future, one flagged `incomplete`, a missing per-term reading and a missing
    configuration key each give `cap = 0`, `paused = 1` and a reason naming the
    term. An absent input never reads as "unlimited", and a configuration key
    this meter does not read is refused (a typo must not read as a setting).
  * **A fact a write depends on is read again inside the write's transaction.**
    `decide` re-reads the newest reading inside the `BEGIN IMMEDIATE` that
    inserts the decision and compares it with the one it used; a different row
    restarts the observation (three attempts), the rule the lease store uses.
  * **A slot is freed only through `LeaseStore.reclaim_slot`.** That call owns
    the process rows, the descendant walk and the pid-plus-creation-time match;
    `liveness(process)` alone would free the slot of a session whose child still
    runs. A living, unreadable or unparseable slot stays **held** and is
    reported.
  * **Two requests at once get one slot.** The meter serialises its own slot
    work with an OS file lock beside the store (`<store>.cap-lock`): a mutex,
    not a lease and not a second store — it holds nothing, survives nothing,
    and the OS releases it when the process dies. Behind it the held slots are
    counted before the insert, and the count is repeated after it: a request
    that finds the store above the cap (a writer that does not use the meter,
    or a cap that shrank) releases its own slot again and refuses. Under the
    mutex two meter requests cannot both pass the count, so exactly one keeps
    the last slot.
  * **A store that exists but cannot be read refuses.** The connection is
    `state_schema.open_control`'s, the tables are required at construction, and
    a busy store is `lock_held` (retryable), never a raw sqlite3 error.

Times are the one UTC shape the lease store writes (`YYYY-MM-DDTHH:MM:SSZ`), so
one clock drives the meter and the slots it takes.

`cap_exceeded` is this module's own refusal code: `interfaces.CODES` is frozen
and has no cap code, and a code cannot be added without changing that file.

Stdlib only, Python 3.10.
"""
import json
import os
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402
import quota  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "CapMeter"

TIME_FORMAT = lease_store.TIME_FORMAT
TIME_EXAMPLE = lease_store.TIME_EXAMPLE

# This module's own refusal code; see the module docstring.
CAP_EXCEEDED = "cap_exceeded"

# 4.3a item 5: the provider terms come from configuration.
REQUIRED_CONFIG = ("lane_peak_bytes", "provider_max_in_flight",
                   "provider_max_input_tokens", "tokens_per_lane")
OPTIONAL_CONFIG = ("max_reading_age_seconds", "lock_timeout_seconds",
                   "busy_timeout_ms")

DEFAULT_MAX_READING_AGE_SECONDS = 60     # two 30 s ticks
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0

# The reading columns, and the order they are inserted in.
READING_COLUMNS = ("free_bytes", "ram_bytes", "wt_bytes", "cache_bytes",
                   "session_bytes", "provider_in_flight",
                   "provider_input_tokens", "provider_credit",
                   "provider_source")

# The newest row **as inserted** (rowid), not by its `at` text: a clock in a
# reading cannot reorder readings, and a corrupt `at` cannot hide a newer row.
_LATEST = ("SELECT rowid AS seq, * FROM cap_readings "
           "ORDER BY seq DESC LIMIT 1")


class CapRefused(RuntimeError):
    """The meter refused a slot request: `code` is `cap_exceeded`."""

    def __init__(self, code, detail=None):
        if code != CAP_EXCEEDED:
            raise ValueError(f"{code!r} is not a CapMeter refusal code")
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE} refused: {code}"
                         + (f": {detail}" if detail else ""))


class Decision(NamedTuple):
    decision_id: str
    at: str
    reading_id: Optional[str]
    cap: int
    paused: bool
    reasons: tuple
    terms: dict

    def as_dict(self):
        return {"decision_id": self.decision_id, "at": self.at,
                "reading_id": self.reading_id, "cap": self.cap,
                "paused": self.paused, "reasons": list(self.reasons),
                "terms": dict(self.terms)}


class Tick(NamedTuple):
    decision: Decision
    reclaimed: tuple
    held: tuple

    def as_dict(self):
        return {"decision": self.decision.as_dict(),
                "reclaimed": list(self.reclaimed),
                "held": [dict(row) for row in self.held]}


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
    """A whole, non-negative number; `None` only where the column allows it."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"{what} is a whole number or None, not {type(value).__name__}")
    if value < 0:
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   f"{what} is not negative ({value})")
    return value


def _text(value, call, what):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ifc.InterfaceRefused(
            INTERFACE, call, ifc.REQUEST_INVALID,
            f"{what} is a non-empty string or None")
    return value


def _credit(value, call):
    """A reported credit as text: non-negative decimal, or None (unreported).

    `"unknown"` is refused here: in a numeric field it would read as a value,
    and an unreported credit is None (4.3a item 5).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   "a credit is text, not a bool")
    text = str(value).strip()
    if not text:
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   "a credit is not empty text")
    for character in text:
        if character not in "0123456789.":
            raise ifc.InterfaceRefused(
                INTERFACE, call, ifc.REQUEST_INVALID,
                f"the credit {value!r} is not a non-negative decimal; an "
                f"unreported credit is None, not text")
    if text.count(".") > 1 or text in (".",):
        raise ifc.InterfaceRefused(INTERFACE, call, ifc.REQUEST_INVALID,
                                   f"the credit {value!r} is not a decimal")
    return text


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
        self._conn = schema.open_control(self.path, create=False)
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
        unknown = sorted(set(table) - set(REQUIRED_CONFIG) - set(OPTIONAL_CONFIG))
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
        table.setdefault("lock_timeout_seconds", DEFAULT_LOCK_TIMEOUT_SECONDS)
        age = table["max_reading_age_seconds"]
        if isinstance(age, bool) or not isinstance(age, int) or age <= 0:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                f"max_reading_age_seconds is a positive whole number")
        wait = table["lock_timeout_seconds"]
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) \
                or wait < 0:
            raise ifc.InterfaceRefused(
                INTERFACE, "open", ifc.REQUEST_INVALID,
                "lock_timeout_seconds is a non-negative number of seconds")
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
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return ifc.InterfaceRefused(
                INTERFACE, call, ifc.LOCK_HELD,
                "the store is busy; the call changed nothing and can be "
                f"retried ({exc})")
        return None

    @contextmanager
    def _writing(self, call):
        """One short transaction; success is returned only after COMMIT."""
        self._require_open(call)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise (self._operational(call, exc) or exc) from None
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
            except sqlite3.OperationalError as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise (self._operational(call, exc) or exc) from None

    @contextmanager
    def _exclusive(self, call):
        """The meter's own mutex (an OS file lock, not a lease).

        A second meter on the same store waits for it; after
        `lock_timeout_seconds` the call refuses `lock_held` and writes nothing.
        A lock that cannot be taken at all (an unopenable path, a directory in
        its place) refuses the same way: the meter never runs unlocked. The one
        byte carries no state; a lock file another process deletes is a
        same-login limit (plan 3.1), not detected here.
        """
        self._require_open(call)
        if self._lock_fd is None:
            try:
                fd = os.open(str(self.path) + ".cap-lock",
                             os.O_RDWR | os.O_CREAT, 0o600)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
            except OSError as exc:
                raise ifc.InterfaceRefused(
                    INTERFACE, call, ifc.LOCK_HELD,
                    f"the meter's lock file cannot be opened ({exc}); nothing "
                    f"was written and the meter will not run unlocked") from None
            self._lock_fd = fd
        deadline = time.monotonic() + float(self.config["lock_timeout_seconds"])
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
        """Store one injected reading; returns its id.

        Every numeric column is a whole, non-negative number or None;
        `provider_credit` is a non-negative decimal text or None. A reading
        with any numeric field missing is stored with `incomplete = 1`, and a
        decision never raises the cap on one.
        """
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
            if column in ("provider_credit", "provider_source"):
                values[column] = _credit(value, "record_reading") \
                    if column == "provider_credit" \
                    else _text(value, "record_reading", column)
            else:
                values[column] = _number(value, "record_reading", column)
        stamp = self._now(at, "record_reading")
        numbers = ("free_bytes", "ram_bytes", "wt_bytes", "cache_bytes",
                   "session_bytes", "provider_in_flight",
                   "provider_input_tokens")
        incomplete = 1 if any(values[name] is None for name in numbers) else 0
        reading_id = "reading-" + uuid.uuid4().hex
        with self._writing("record_reading") as conn:
            conn.execute(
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
        row = self._conn.execute(_LATEST).fetchone()
        return None if row is None else (row["seq"], tuple(row), row)

    # -- the decision -----------------------------------------------------
    def decide(self, now=None):
        """Compute and store one decision from the newest reading."""
        self._require_open("decide")
        at = self._now(now, "decide")
        for _attempt in range(3):
            observed = self._latest()
            cap, paused, reasons, terms = self._compute(observed, at)
            decision_id = "decision-" + uuid.uuid4().hex
            reading_id = None if observed is None else observed[2]["id"]
            written = False
            with self._writing("decide") as conn:
                fresh = conn.execute(_LATEST).fetchone()
                current = None if fresh is None else (fresh["seq"],
                                                      tuple(fresh))
                if current == (None if observed is None else observed[:2]):
                    conn.execute(
                        "INSERT INTO cap_decisions(id, reading_id, at, cap, "
                        "terms, paused, reasons) VALUES(?, ?, ?, ?, ?, ?, ?)",
                        (decision_id, reading_id, at, cap,
                         json.dumps(terms, sort_keys=True, default=str),
                         int(bool(paused)),
                         json.dumps(reasons, sort_keys=True, default=str)))
                    written = True
            if written:
                return Decision(decision_id, at, reading_id, cap, bool(paused),
                                tuple(reasons), terms)
        raise ifc.InterfaceRefused(
            INTERFACE, "decide", ifc.LOCK_HELD,
            "the newest reading kept changing while the decision was written; "
            "nothing was stored and the call can be retried")

    def _compute(self, observed, at):
        """(cap, paused, reasons, terms) from the observed reading row."""
        config = self.config
        if observed is None:
            return self._closed([_reason("reading", "reading_missing",
                                         "no reading was recorded")])
        row = observed[2]
        try:
            then = _parse_time(row["at"], "decide")
        except ifc.InterfaceRefused:
            return self._closed(
                [_reason("reading", "reading_unreadable",
                         f"the reading's at {row['at']!r} is not a time")])
        current = _parse_time(at, "decide")
        age = (current - then).total_seconds()
        if age > config["max_reading_age_seconds"]:
            return self._closed(
                [_reason("reading", "reading_stale",
                         f"the reading is {int(age)} s old; the limit is "
                         f"{config['max_reading_age_seconds']} s")])
        if age < 0:
            return self._closed(
                [_reason("reading", "reading_from_the_future",
                         f"the reading is {-int(age)} s ahead of the clock")])
        if row["incomplete"]:
            return self._closed(
                [_reason("reading", "reading_incomplete",
                         "the reading is flagged incomplete")])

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
        elif credit is not None and float(credit) == 0:
            reasons.append(_reason("provider", "provider_exhausted",
                                   "the reported credit is 0"))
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
        for entry in tick.reasons:
            reasons.append({"term": "quota", "reason": entry.get("term"),
                            "detail": {key: value for key, value in
                                       entry.items() if key != "term"}})

        cap = min(terms[term]["slots"] for term in
                  ("ram", "disk", "wt_class", "provider"))
        paused = bool(reasons) or tick.paused or cap == 0
        if cap == 0 and not reasons:
            reasons.append(_reason("cap", "cap_zero",
                                   "every term allows no new slot"))
        terms["cap"] = cap
        return cap, paused, reasons, terms

    @staticmethod
    def _closed(reasons):
        return 0, True, reasons, {"cap": 0}

    # -- slots ------------------------------------------------------------
    def slots(self):
        """The held slots, as the lease store has them; [] is legitimate."""
        self._require_open("slots")
        return self._leases.held_slots()

    def sweep(self, now=None):
        """Try to free every held slot through the lease store's own walk.

        Returns (reclaimed slot ids, held rows with the refusal code). A busy
        store is `lock_held` (retryable); every other refusal means the slot is
        **held** and is reported, never freed.
        """
        self._require_open("sweep")
        reclaimed = []
        held = []
        for slot in self._leases.held_slots():
            try:
                self._leases.reclaim_slot(slot.slot_id)
            except ifc.InterfaceRefused as exc:
                if exc.code == ifc.LOCK_HELD:
                    raise
                held.append({"slot_id": slot.slot_id, "reason": exc.code,
                             "detail": exc.detail})
            else:
                reclaimed.append(slot.slot_id)
        return reclaimed, held

    def tick(self, now=None):
        """One tick: free what is gone, then decide the cap."""
        with self._exclusive("tick"):
            reclaimed, held = self.sweep(now)
            decision = self.decide(now)
        return Tick(decision, tuple(reclaimed), tuple(held))

    def request_slot(self, lane, session_id, agent=None, ttl_seconds=0,
                     now=None):
        """Take one slot if the cap allows it; `cap_exceeded` otherwise.

        The decision is written first (so a refusal names the reading and the
        terms it used), then the held slots are counted and the slot is taken
        through `LeaseStore.acquire_slot`. The count is repeated after the
        insert: a slot that is not among the first `cap` is released again and
        refused, so two requests cannot both keep the last slot.
        """
        self._require_open("request_slot")
        with self._exclusive("request_slot"):
            decision = self.decide(now)
            if decision.paused or decision.cap <= 0:
                raise CapRefused(
                    CAP_EXCEEDED,
                    "the cap is " + str(decision.cap) + " and paused="
                    + str(int(decision.paused)) + ": "
                    + json.dumps(list(decision.reasons), sort_keys=True))
            held = self._leases.held_slots()
            if len(held) >= decision.cap:
                raise CapRefused(
                    CAP_EXCEEDED,
                    f"{len(held)} of {decision.cap} slots are held")
            slot = self._leases.acquire_slot(lane, session_id, agent,
                                             ttl_seconds)
            fresh = self._leases.held_slots()
            if len(fresh) > decision.cap:
                self._leases.release_slot(slot.slot_id, session_id)
                raise CapRefused(
                    CAP_EXCEEDED,
                    f"{len(fresh)} slots are held for a cap of "
                    f"{decision.cap}; this request released its own again")
            return slot


def _reason(term, reason, detail=None):
    entry = {"term": term, "reason": reason}
    if detail is not None:
        entry["detail"] = detail
    return entry
