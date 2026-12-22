#!/usr/bin/env python3
"""remote_writes — LED-4: one holder, one attempt, one lookup, one row.

Every write the harness sends outside its own volume is a **remote write**, and
a crash in the middle of one must neither lose it nor send it twice. The rules,
in the order they bind:

**A. One holder.** A `send` or a `reconcile` first takes the project's
remote-write lease, with the calling process in its list, *before* it writes any
row, and releases it in a `finally` after the call has returned. Whoever holds
it knows that the former writer has finished or is dead. An own lease that has
expired is taken anew; a busy repo is refused `lease_held` and leaves no row.
The repo is the project's, from configuration and the adapter, never the
caller's: a call naming another repo is refused.

**B. One attempt at a time.** Before the adapter is called, one transaction
checks the lease again and sets, by compare-and-set on what it read, the state
`WRITTEN` **and** a result row `OUTCOME_UNKNOWN` carrying the attempt's time and
number. A kill at any later point therefore leaves *in doubt*, never an old
`NOT_FOUND`, and exactly one of two takers wins.

**C. Only a lookup decides** — after the call, and in `reconcile`:

  * found once, same key, kind, target and content hash → `LANDED`, then
    `CONFIRMED`, in one transaction that reads the rows again;
  * found, but another content or target → stays `OUTCOME_UNKNOWN`, reported as
    a mismatch, never repeated by itself;
  * found more than once → stays `OUTCOME_UNKNOWN`, reported as a duplicate;
  * the lookup failed in **any** way → stays `OUTCOME_UNKNOWN`, and a sweep
    goes on with the next intent;
  * **not found is not "not written"**: it becomes `NOT_FOUND` only while the
    lease is held, the attempt is older than `settle_seconds` (default 120,
    supplied per project), and two lookups at least ten seconds apart, both
    after that time, find nothing. Clock and sleep are injected.

**D. A repeat only from `NOT_FOUND`**, through B again.

**E. An exception from the call.** Only two things prove that nothing left: a
refusal by the gate (`OutboundGateRefused`, a `PermissionError`) and an
exception before the adapter was entered. Both withdraw the attempt — the state
returns to `INTENDED` and its result row is deleted — so the same key may be
sent again once the cause is gone, with no reconcile. Every other exception,
`lock_held`, `version_conflict` and `key_lookup_missing` included, is doubt and
goes to C.

**F. Same key, other content, kind or target** is refused with its own message
in every state and nothing is sent; the same key with the same content on a
`CONFIRMED` intent returns the stored result.

**G. An `INTENDED` intent whose object is found at the remote** settles like C.

**H. Success only after `COMMIT`.** No sqlite3 or adapter exception leaves this
module raw, and `confirm()` reads the stored `LANDED` row — it takes no result
from its caller. The intent and result rows *are* the record of the write (the
lead's ruling): no ledger event is written here.

**I. Drift.** `drift()` reports an object carrying a `bvh:` key with no intent
row, two objects with one key, objects of the code host, and a listing that
failed or was partial — the last as *not checked*, never as clean. A person's
comment without a key is ordinary; the harness's own bot account's object
without a key is drift.

The adapter is used only through `OutboundGate.gated_tracker(...)` or
`gated_code_host(...)`; a raw adapter is refused (`policy_refused`). The store
is opened through `state_schema.open_control` with its two tables required; a
busy store is `lock_held` and every sqlite3 error is a documented refusal.

Stdlib only, Python 3.10.
"""
import contextlib
import hashlib
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import outbound_gate  # noqa: E402
import state_schema as schema  # noqa: E402

INTERFACE = "RemoteWriter"
KEY_PREFIX = "bvh:"
TABLES = ("remote_write_intents", "remote_write_results")
INTENT_STATES = schema.REMOTE_WRITE_STATES
KINDS = schema.REMOTE_WRITE_KINDS
OUTCOMES = schema.REMOTE_WRITE_OUTCOMES
KEY_PLACEMENTS = ("comment:last-line", "body:last-line", "pr:last-line",
                  "commit:trailer", "check:summary-last-line")
OPEN_STATES = ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SETTLE_SECONDS = 120
SETTLE_GAP_SECONDS = 10


class RemoteWriteRefused(ifc.InterfaceRefused):
    """A refusal of the write path, with a code from the interface's list."""

    def __init__(self, call, code, detail=None):
        super().__init__(INTERFACE, call, code, detail)


class Intent(NamedTuple):
    intent_id: str
    key: str
    kind: str
    state: str
    target: str
    key_placement: str
    ticket_key: Optional[str]
    run_id: Optional[str]
    body_hash: str
    body_ref: Optional[str]
    created_by: str
    created_at: str


class Result(NamedTuple):
    intent_id: str
    outcome: str
    remote_id: Optional[str]
    remote_url: Optional[str]
    read_back: Optional[str]
    body_hash: Optional[str]
    written_at: Optional[str]
    confirmed_at: Optional[str]
    reconcile_seq: Optional[int]


class Drift(NamedTuple):
    key: str
    remote_id: str
    kind: str
    why: str


class WriteOutcome(NamedTuple):
    intent: Intent
    result: Optional[Result]
    sent: bool
    why: str


def _iso(stamp):
    return datetime.fromtimestamp(float(stamp), tz=timezone.utc).strftime(
        TIME_FORMAT)


def _epoch(text):
    return datetime.strptime(str(text), TIME_FORMAT).replace(
        tzinfo=timezone.utc).timestamp()


def _text(value, call, name, allow_empty=False):
    if not isinstance(value, str):
        raise RemoteWriteRefused(call, ifc.ARGUMENT_MISSING,
                                 f"{name} must be text")
    if not allow_empty and not value.strip():
        raise RemoteWriteRefused(call, ifc.ARGUMENT_MISSING, f"no {name} given")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise RemoteWriteRefused(call, ifc.ARGUMENT_MISSING,
                                 f"{name} cannot be encoded as UTF-8") from None
    return value


def _is_locked(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def body_with_key(body, key, placement="comment:last-line"):
    """The text that goes out: the body with the key on its last line."""
    body = body or ""
    if placement == "commit:trailer":
        return body.rstrip("\n") + "\n\nBvh-Intent: " + key
    return body.rstrip("\n") + ("\n" if body.strip() else "") + key


def body_hash(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


class RemoteWriter:
    """The intent/result store, the lease and the write sequence."""

    def __init__(self, path, *, lane, policy, repo, bot_account=None,
                 settle_seconds=SETTLE_SECONDS, scanner=None, clock=None,
                 sleep=None, processes=None, lease_store=None, gate=None,
                 owner_id=None, created_by=None, scan_timeout=10.0):
        self.path = Path(path)
        self.lane = _text(lane, "start", "lane")
        self.repo = _text(repo, "start", "repo")
        self.bot_account = bot_account
        self.settle_seconds = float(settle_seconds)
        self.owner_id = _text(owner_id or created_by or lane, "start",
                              "owner id")
        self.created_by = _text(created_by or lane, "start", "created_by")
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self._conn = schema.open_control(self.path, create=False)
        try:
            schema.require_tables(self._conn, TABLES)
        except Exception:
            self._conn.close()
            self._conn = None
            raise
        self._gate = gate or outbound_gate.OutboundGate(
            conn=self._conn, lane=self.lane, policy=policy, scanner=scanner,
            scan_timeout=scan_timeout)
        self._leases = lease_store or leases_module.LeaseStore(self.path)
        self._processes = tuple((ifc.ProcessIdentity.current(),)
                                if processes is None else processes)
        if not self._processes:
            raise RemoteWriteRefused("start", ifc.ARGUMENT_MISSING,
                                     "a write takes the lease with its own "
                                     "process in the list")

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require_open(self, call):
        if self._conn is None:
            raise RemoteWriteRefused(call, ifc.SCHEMA_REFUSED,
                                     "the store is closed")

    @contextlib.contextmanager
    def _writing(self, call):
        """One short transaction; a busy store is `lock_held`, never raw."""
        self._require_open(call)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise self._operational(call, exc) from None
        try:
            yield self._conn
        except BaseException:
            self._rollback()
            raise
        else:
            try:
                self._conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._rollback()
                raise self._operational(call, exc) from None

    def _rollback(self):
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @staticmethod
    def _operational(call, exc):
        if _is_locked(exc):
            return RemoteWriteRefused(call, ifc.LOCK_HELD,
                                      f"the store is held: {exc}")
        return RemoteWriteRefused(call, ifc.SCHEMA_REFUSED,
                                  f"{type(exc).__name__}: {exc}")

    # -- reads -------------------------------------------------------------
    def _intent(self, row):
        return Intent(intent_id=row["intent_id"], key=row["key"],
                      kind=row["kind"], state=row["state"],
                      target=row["target"],
                      key_placement=row["key_placement"],
                      ticket_key=row["ticket_key"], run_id=row["run_id"],
                      body_hash=row["body_hash"], body_ref=row["body_ref"],
                      created_by=row["created_by"],
                      created_at=row["created_at"])

    @staticmethod
    def _result(row):
        if row is None:
            return None
        return Result(intent_id=row["intent_id"], outcome=row["outcome"],
                      remote_id=row["remote_id"], remote_url=row["remote_url"],
                      read_back=row["read_back"], body_hash=row["body_hash"],
                      written_at=row["written_at"],
                      confirmed_at=row["confirmed_at"],
                      reconcile_seq=row["reconcile_seq"])

    def intent(self, intent_id):
        self._require_open("intent")
        row = self._conn.execute(
            "SELECT * FROM remote_write_intents WHERE intent_id=?",
            (intent_id,)).fetchone()
        return self._intent(row) if row is not None else None

    def intent_by_key(self, key):
        self._require_open("intent_by_key")
        row = self._conn.execute(
            "SELECT * FROM remote_write_intents WHERE key=?", (key,)).fetchone()
        return self._intent(row) if row is not None else None

    def result(self, intent_id):
        self._require_open("result")
        return self._result(self._conn.execute(
            "SELECT * FROM remote_write_results WHERE intent_id=?",
            (intent_id,)).fetchone())

    def intents(self, state=None):
        self._require_open("intents")
        sql = "SELECT * FROM remote_write_intents"
        args = ()
        if state is not None:
            if state not in INTENT_STATES:
                raise RemoteWriteRefused("intents", ifc.ARGUMENT_MISSING,
                                         f"{state!r} is not an intent state")
            sql += " WHERE state=?"
            args = (state,)
        return [self._intent(row) for row in
                self._conn.execute(sql + " ORDER BY created_at, intent_id",
                                   args).fetchall()]

    def pending(self):
        return [intent for intent in self.intents()
                if intent.state in OPEN_STATES]

    def _adapter_repo(self, adapter):
        inner = getattr(adapter, "_inner", None)
        for source in (adapter, inner):
            value = getattr(source, "repo", None)
            if isinstance(value, str) and value:
                return value
        seed = getattr(adapter, "contract_seed", None)
        if callable(seed):
            value = (seed() or {}).get("repo")
            if isinstance(value, str) and value:
                return value
        return None

    def _require_same_repo(self, adapter, call):
        other = self._adapter_repo(adapter)
        if other is not None and other != self.repo:
            raise RemoteWriteRefused(
                call, ifc.LEASE_INVALID,
                f"the adapter serves {other!r}, not this writer's {self.repo!r}; "
                f"an unrelated repo is refused")

    # -- A: the one holder -------------------------------------------------
    def _take_lease(self, ttl_seconds):
        """The repo's remote-write lease for this writer, taken or reused."""
        for lease in self._leases.held(scope=self.repo):
            if lease.kind != "remote_write":
                continue
            if lease.owner_id != self.owner_id:
                raise RemoteWriteRefused(
                    "lease", ifc.LEASE_HELD,
                    f"{self.repo} is held by {lease.owner_id!r}")
            if str(lease.ends_at) > _iso(self._clock()):
                return lease, False          # mine, still live: reuse it
            try:                             # mine and expired: take it anew
                self._leases.reclaim(lease.lease_id, ())
            except ifc.InterfaceRefused as exc:
                raise RemoteWriteRefused("lease", ifc.LEASE_HELD,
                                         f"an expired own lease could not be "
                                         f"taken anew ({exc.code})") from None
        try:
            return self._leases.acquire_remote_write(
                self.repo, self.owner_id, self._processes, ttl_seconds), True
        except ifc.InterfaceRefused as exc:
            code = exc.code if exc.code in (ifc.LEASE_HELD, ifc.LEASE_INVALID,
                                            ifc.LOCK_HELD) else ifc.LEASE_HELD
            raise RemoteWriteRefused("lease", code,
                                     f"the repo's lease was not taken "
                                     f"({exc.code})") from None

    @contextlib.contextmanager
    def holding(self, ttl_seconds=60):
        """Take the lease before any row, release it after the call returns."""
        lease, taken = self._take_lease(ttl_seconds)
        try:
            yield lease
        finally:
            if taken:
                try:
                    self._leases.release(lease.lease_id, self.owner_id,
                                         "the write path is done")
                except ifc.InterfaceRefused:
                    pass

    def _require_lease(self, call):
        for lease in self._leases.held(scope=self.repo):
            if lease.kind != "remote_write":
                continue
            if lease.owner_id != self.owner_id:
                raise RemoteWriteRefused(call, ifc.LEASE_HELD,
                                         f"{self.repo} is held by "
                                         f"{lease.owner_id!r}")
            if str(lease.ends_at) <= _iso(self._clock()):
                raise RemoteWriteRefused(
                    call, ifc.LEASE_NOT_HELD,
                    f"the lease of {self.repo} has ended; nothing is written")
            return lease
        raise RemoteWriteRefused(call, ifc.LEASE_NOT_HELD,
                                 f"no live lease for {self.repo}")

    # -- F and D: the key's one write --------------------------------------
    def begin(self, adapter, kind, target, body="", key=None, ticket_key=None,
              run_id=None, key_placement="comment:last-line", created_by=None):
        """The intent row, or the mode in which this key may be used again."""
        self._require_gated(adapter, "begin")
        if kind not in KINDS:
            raise RemoteWriteRefused("begin", ifc.ARGUMENT_MISSING,
                                     f"{kind!r} is not a remote-write kind")
        target = _text(target, "begin", "target")
        body = _text(body, "begin", "body", allow_empty=True)
        if key_placement not in KEY_PLACEMENTS:
            raise RemoteWriteRefused("begin", ifc.ARGUMENT_MISSING,
                                     f"{key_placement!r} is not a placement")
        if key is not None:
            key = _text(key, "begin", "key")
            if not key.startswith(KEY_PREFIX) or len(key) == len(KEY_PREFIX):
                raise RemoteWriteRefused("begin", ifc.INTENT_KEY_REQUIRED,
                                         f"a key is {KEY_PREFIX}<intent id>")
        intent_id = key[len(KEY_PREFIX):] if key else "rw-" + uuid.uuid4().hex
        key = key or KEY_PREFIX + intent_id
        text = body_with_key(body, key, key_placement)
        candidate = Intent(
            intent_id=intent_id, key=key, kind=kind, state="INTENDED",
            target=target, key_placement=key_placement, ticket_key=ticket_key,
            run_id=run_id, body_hash=body_hash(text), body_ref=None,
            created_by=_text(created_by or self.created_by, "begin",
                             "created_by"),
            created_at=_iso(self._clock()))
        with self._writing("begin") as conn:
            stored = conn.execute(
                "SELECT * FROM remote_write_intents WHERE key=?",
                (key,)).fetchone()
            if stored is not None:
                held = self._intent(stored)
                result = self._result(conn.execute(
                    "SELECT * FROM remote_write_results WHERE intent_id=?",
                    (held.intent_id,)).fetchone())
                self._same_write_or_refuse(held, candidate)
                if held.state == "CONFIRMED":
                    return held, "confirmed", result
                if held.state == "INTENDED" and result is None:
                    return held, "retry", None      # an attempt was withdrawn
                if (held.state in OPEN_STATES and result is not None
                        and result.outcome == "NOT_FOUND"):
                    return held, "retry", result
                return held, "doubt", result
            try:
                conn.execute(
                    "INSERT INTO remote_write_intents(intent_id, key, kind, "
                    "state, target, key_placement, ticket_key, run_id, "
                    "body_hash, body_ref, created_by, created_at) "
                    "VALUES(?, ?, ?, 'INTENDED', ?, ?, ?, ?, ?, NULL, ?, ?)",
                    (candidate.intent_id, candidate.key, candidate.kind,
                     candidate.target, candidate.key_placement,
                     candidate.ticket_key, candidate.run_id,
                     candidate.body_hash, candidate.created_by,
                     candidate.created_at))
            except sqlite3.IntegrityError as exc:
                raise RemoteWriteRefused(
                    "begin", ifc.REQUEST_INVALID,
                    f"the key {key} could not be claimed: {exc}") from None
            return candidate, "new", None

    @staticmethod
    def _same_write_or_refuse(held, candidate):
        if (held.body_hash, held.kind, held.target) != (
                candidate.body_hash, candidate.kind, candidate.target):
            raise RemoteWriteRefused(
                "begin", ifc.REQUEST_ID_REUSED,
                f"the key {held.key} carries another write "
                f"(kind {held.kind!r}, target {held.target!r}, content "
                f"{held.body_hash[:12]}); nothing is sent")

    # -- B: one attempt, marked before the call ----------------------------
    def claim(self, intent):
        """`INTENDED`/`NOT_FOUND` → one `WRITTEN` attempt, marked in doubt."""
        now = _iso(self._clock())
        with self._writing("claim") as conn:
            row = conn.execute("SELECT * FROM remote_write_intents "
                               "WHERE intent_id=?",
                               (intent.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("claim", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            state = row["state"]
            attempt = 0
            self._require_lease("claim")
            if state != "INTENDED":
                result = self._result(conn.execute(
                    "SELECT * FROM remote_write_results WHERE intent_id=?",
                    (intent.intent_id,)).fetchone())
                if not (state == "WRITTEN" and result is not None
                        and result.outcome == "NOT_FOUND"):
                    raise RemoteWriteRefused(
                        "claim", ifc.ILLEGAL_TRANSITION,
                        f"the intent is {state}; a repeat starts only from "
                        f"NOT_FOUND")
                attempt = int(result.reconcile_seq or 0) + 1
            changed = conn.execute(
                "UPDATE remote_write_intents SET state='WRITTEN' "
                "WHERE intent_id=? AND state=?", (intent.intent_id, state))
            if changed.rowcount != 1:
                raise RemoteWriteRefused("claim", ifc.ILLEGAL_TRANSITION,
                                         "another taker claimed this attempt")
            self._write_result(conn, intent, "OUTCOME_UNKNOWN",
                               written_at=now, reconcile_seq=attempt)
        return intent._replace(state="WRITTEN")

    def _write_result(self, conn, intent, outcome, *, remote_id=None,
                      remote_url=None, read_back=None, written_at=None,
                      reconcile_seq=0, confirmed_at=None):
        if outcome not in OUTCOMES:
            raise RemoteWriteRefused("record", ifc.ARGUMENT_MISSING,
                                     f"{outcome!r} is not an outcome")
        row = conn.execute("SELECT * FROM remote_write_results WHERE "
                           "intent_id=?", (intent.intent_id,)).fetchone()
        values = (outcome, remote_id, remote_url, read_back, intent.body_hash,
                  written_at or _iso(self._clock()), confirmed_at,
                  int(reconcile_seq))
        try:
            if row is None:
                conn.execute(
                    "INSERT INTO remote_write_results(intent_id, outcome, "
                    "remote_id, remote_url, read_back, body_hash, written_at, "
                    "confirmed_at, reconcile_seq) VALUES(?, ?, ?, ?, ?, ?, ?, "
                    "?, ?)", (intent.intent_id,) + values)
            else:
                conn.execute(
                    "UPDATE remote_write_results SET outcome=?, remote_id=?, "
                    "remote_url=?, read_back=?, body_hash=?, written_at=?, "
                    "confirmed_at=?, reconcile_seq=? WHERE intent_id=?",
                    values + (intent.intent_id,))
        except sqlite3.Error as exc:
            raise self._operational("record", exc) from None
        return self._result(conn.execute(
            "SELECT * FROM remote_write_results WHERE intent_id=?",
            (intent.intent_id,)).fetchone())

    # -- E: withdraw an attempt that provably sent nothing -----------------
    def _withdraw(self, intent):
        with self._writing("withdraw") as conn:
            conn.execute("DELETE FROM remote_write_results WHERE intent_id=?",
                         (intent.intent_id,))
            conn.execute("UPDATE remote_write_intents SET state='INTENDED' "
                         "WHERE intent_id=?", (intent.intent_id,))
        return intent._replace(state="INTENDED")

    # -- C: the lookup decides ---------------------------------------------
    @staticmethod
    def _require_gated(adapter, call):
        if not isinstance(adapter, (outbound_gate.GatedTrackerAdapter,
                                    outbound_gate.GatedCodeHost)):
            raise RemoteWriteRefused(
                call, ifc.POLICY_REFUSED,
                "an adapter is used through OutboundGate.gated_tracker(...) or "
                "gated_code_host(...); a raw adapter skips the incident check "
                "and the data_policy")

    def _listing(self, adapter, intent):
        """The objects carrying the key from the adapter's listing, or None."""
        reader = getattr(adapter, "read_comments", None)
        if not callable(reader):
            return None
        try:
            comments = reader(intent.target)
        except Exception:
            return None
        if not isinstance(comments, list):
            return None
        return [comment for comment in comments
                if getattr(comment, "key", None) == intent.key]

    def _doubt(self, intent, result, why):
        kept = result
        if kept is None or kept.outcome == "LANDED":
            with self._writing("doubt") as conn:
                kept = self._write_result(
                    conn, intent, "OUTCOME_UNKNOWN",
                    written_at=(kept.written_at if kept is not None else None),
                    reconcile_seq=(kept.reconcile_seq if kept is not None
                                   else 0))
        return WriteOutcome(intent._replace(state="OUTCOME_UNKNOWN"), kept,
                            False, why)

    def settle(self, adapter, intent, settle_seconds=None):
        """Decide one open intent from a lookup, and nothing else."""
        self._require_gated(adapter, "settle")
        stored = self.intent(intent.intent_id)
        if stored is None:
            raise RemoteWriteRefused("settle", ifc.ARGUMENT_MISSING,
                                     "the intent row is gone")
        if stored.state == "CONFIRMED":
            return WriteOutcome(stored, self.result(stored.intent_id), False,
                                "already confirmed")
        current = self.result(stored.intent_id)
        listing = self._listing(adapter, stored)
        try:
            found = adapter.lookup_by_key(stored.key)
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.KEY_LOOKUP_MISSING:
                if current is None and stored.state == "INTENDED":
                    return WriteOutcome(stored, None, False,
                                        "no attempt was made yet and nothing is "
                                        "at the remote; the same key may be sent")
                return self._settle_not_found(adapter, stored, settle_seconds)
            return self._doubt(stored, current,
                               f"the lookup answered {exc.code}; the intent "
                               f"stays in doubt and the sweep goes on")
        except Exception:                      # every other type too
            return self._doubt(stored, current,
                               "the lookup failed; the intent stays in doubt "
                               "and the sweep goes on")
        if listing is not None and len(listing) > 1:
            return self._doubt(stored, current,
                               f"{len(listing)} objects carry {stored.key}: in "
                               f"doubt, reported as a duplicate, never repeated")
        if listing is not None and not listing:
            return self._doubt(stored, current,
                               "the listing shows no object for the key while "
                               "the lookup found one: the listing is partial, "
                               "in doubt")
        if getattr(found, "key", None) != stored.key:
            return self._doubt(stored, current,
                               "the lookup answered another key: in doubt")
        same = (getattr(found, "kind", None) == stored.kind
                and getattr(found, "body_hash", None) == stored.body_hash)
        if not same:
            return self._doubt(
                stored, current,
                "the object at the remote is not this write (content or kind "
                "differ): in doubt, never repeated by itself")
        with self._writing("settle") as conn:
            row = conn.execute("SELECT * FROM remote_write_intents WHERE "
                               "intent_id=?",
                               (stored.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("settle", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            if row["state"] == "CONFIRMED":
                return WriteOutcome(self._intent(row), self._result(
                    conn.execute("SELECT * FROM remote_write_results WHERE "
                                 "intent_id=?",
                                 (stored.intent_id,)).fetchone()), False,
                    "already confirmed")
            landed = self._write_result(
                conn, stored, "LANDED",
                remote_id=getattr(found, "remote_id", None),
                read_back=getattr(found, "body_hash", None),
                written_at=(current.written_at if current is not None else None),
                reconcile_seq=(int(current.reconcile_seq or 0)
                               if current is not None else 0))
            confirmed = self._confirm_on(conn, stored, landed)
        return WriteOutcome(confirmed, landed, False, "landed and confirmed")

    def _settle_not_found(self, adapter, intent, settle_seconds=None):
        """`NOT_FOUND` needs the lease, age and two empty lookups ten seconds apart."""
        window = float(self.settle_seconds if settle_seconds is None
                       else settle_seconds)
        current = self.result(intent.intent_id)
        attempt = current.written_at if current is not None else None
        if attempt is None or self._clock() - _epoch(attempt) < window:
            return self._doubt(intent, current,
                               f"not found yet, but the attempt is younger than "
                               f"{window:g}s: in doubt, not NOT_FOUND")
        self._sleep(SETTLE_GAP_SECONDS)
        try:
            adapter.lookup_by_key(intent.key)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                return self._doubt(intent, current,
                                   f"the second lookup failed ({exc.code}): in "
                                   f"doubt")
        except Exception:
            return self._doubt(intent, current,
                               "the second lookup failed: in doubt")
        else:
            return self._doubt(intent, current,
                               "an object appeared between the two lookups: in "
                               "doubt")
        self._require_lease("settle")          # the lease is still held
        with self._writing("settle") as conn:
            row = conn.execute("SELECT * FROM remote_write_intents WHERE "
                               "intent_id=?",
                               (intent.intent_id,)).fetchone()
            if row is None or row["state"] not in OPEN_STATES:
                return self._doubt(intent, current,
                                   "the intent closed while settling: in doubt")
            gone = self._write_result(
                conn, intent, "NOT_FOUND",
                written_at=(current.written_at if current is not None else None),
                reconcile_seq=(int(current.reconcile_seq or 0)
                               if current is not None else 0))
        return WriteOutcome(intent._replace(state="WRITTEN"), gone, False,
                            "not found twice after the settle window: the same "
                            "key may be written again")

    # -- H: confirm reads the stored landed row ---------------------------
    def _confirm_on(self, conn, intent, result):
        if result is None or result.outcome != "LANDED":
            raise RemoteWriteRefused("confirm", ifc.ARGUMENT_MISSING,
                                     "an intent is confirmed only on a stored "
                                     "LANDED result")
        conn.execute("UPDATE remote_write_results SET confirmed_at=? "
                     "WHERE intent_id=?",
                     (_iso(self._clock()), intent.intent_id))
        conn.execute("UPDATE remote_write_intents SET state='CONFIRMED' "
                     "WHERE intent_id=?", (intent.intent_id,))
        return intent._replace(state="CONFIRMED")

    def confirm(self, intent):
        with self._writing("confirm") as conn:
            stored = self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (intent.intent_id,)).fetchone())
            row = conn.execute("SELECT state FROM remote_write_intents WHERE "
                               "intent_id=?",
                               (intent.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("confirm", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            if row["state"] == "CONFIRMED":
                return intent._replace(state="CONFIRMED")
            confirmed = self._confirm_on(conn, intent, stored)
        return confirmed

    # -- A, B, C, D: send ---------------------------------------------------
    def send(self, adapter, call, *, kind, target, body="", key=None,
             ticket_key=None, run_id=None, key_placement="comment:last-line",
             ttl_seconds=60, settle_seconds=None):
        """One attempt: the lease, the claim, the call, the lookup, the row."""
        self._require_gated(adapter, "send")
        self._require_same_repo(adapter, "send")
        if not callable(call):
            raise RemoteWriteRefused("send", ifc.ARGUMENT_MISSING,
                                     "the call is not callable")
        with self.holding(ttl_seconds):
            intent, mode, result = self.begin(
                adapter, kind, target, body=body, key=key,
                ticket_key=ticket_key, run_id=run_id,
                key_placement=key_placement)
            if mode == "confirmed":
                return WriteOutcome(intent, result, False,
                                    "already confirmed; the stored result is "
                                    "returned")
            if mode == "doubt":
                return self.settle(adapter, intent, settle_seconds)
            intent = self.claim(intent)       # the lease is checked in its transaction
            try:
                call(adapter, intent.key)
            except outbound_gate.OutboundGateRefused as exc:
                self._withdraw(intent)
                raise RemoteWriteRefused(
                    "send", exc.code,
                    f"the gate refused the write ({exc.reason}); nothing left, "
                    f"so the same key may be sent again once the cause is gone"
                ) from None
            except RemoteWriteRefused:
                self._withdraw(intent)
                raise
            except Exception:
                return self.settle(adapter, intent,
                                   settle_seconds)._replace(sent=True)
            return self.settle(adapter, intent, settle_seconds)._replace(
                sent=True)

    # -- A, C, D, G: reconcile ---------------------------------------------
    def reconcile(self, adapter, keys=None, settle_seconds=None):
        self._require_gated(adapter, "reconcile")
        with self.holding():
            outcomes = []
            for intent in self.pending():
                if keys is not None and intent.key not in keys:
                    continue
                try:
                    outcomes.append(self.settle(adapter, intent,
                                                settle_seconds))
                except RemoteWriteRefused as exc:
                    outcomes.append(WriteOutcome(
                        intent, self.result(intent.intent_id), False,
                        f"refused while settling ({exc.code}): the sweep goes "
                        f"on"))
                except Exception as exc:
                    outcomes.append(WriteOutcome(
                        intent, self.result(intent.intent_id), False,
                        f"could not settle ({type(exc).__name__}): the sweep "
                        f"goes on"))
            return outcomes

    # -- I: drift ----------------------------------------------------------
    def drift(self, adapter, ticket_key):
        """What is at the remote and not accounted for by an intent row."""
        self._require_gated(adapter, "drift")
        findings = []
        reader = getattr(adapter, "read_comments", None)
        if not callable(reader):
            findings.append(Drift("", "", "listing:not-checked",
                                  "the adapter cannot list its objects"))
            return findings
        try:
            comments = reader(ticket_key)
        except Exception:
            findings.append(Drift("", str(ticket_key), "listing:not-checked",
                                  "the listing failed; nothing is clean"))
            return findings
        if not isinstance(comments, list):
            findings.append(Drift("", str(ticket_key), "listing:not-checked",
                                  "the listing is not a list"))
            return findings
        by_key = {}
        for comment in comments:
            key = getattr(comment, "key", None)
            remote_id = str(getattr(comment, "comment_id", ""))
            if not key:
                author = getattr(comment, "author_id", None)
                if self.bot_account is not None and author == self.bot_account:
                    findings.append(Drift(
                        "", remote_id, "comment:no-key",
                        "an object by the harness's own account without a key"))
                continue
            if not isinstance(key, str) or not key.startswith(KEY_PREFIX):
                continue
            by_key.setdefault(key, []).append(remote_id)
        for key, remote_ids in by_key.items():
            if len(remote_ids) > 1:
                findings.append(Drift(
                    key, ",".join(remote_ids), "comment:duplicate",
                    f"{len(remote_ids)} objects carry one key"))
            if self.intent_by_key(key) is None:
                findings.append(Drift(
                    key, remote_ids[0], "comment:no-intent",
                    "the object carries a key with no intent row: written "
                    "outside this path"))
        host = getattr(adapter, "list_prs", None)
        if callable(host):
            try:
                prs = host(ticket_key)
            except Exception:
                findings.append(Drift("", str(ticket_key),
                                      "host:not-checked",
                                      "the code host's listing failed"))
                prs = None
            for view in prs or ():
                body = getattr(view, "head_ref", "") or ""
                if body.startswith(KEY_PREFIX) and \
                        self.intent_by_key(body) is None:
                    findings.append(Drift(
                        body, str(getattr(view, "number", "")),
                        "host:no-intent",
                        "a code-host object carries a key with no intent row"))
        return findings
