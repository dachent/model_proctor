#!/usr/bin/env python3
"""remote_writes — LED-4 on `control.db`: intent, key, write, result, reconcile.

Every write the harness sends outside its own volume — a tracker comment or
transition, a published plan, a PR, a merge, a check, an approval, a page — is
a **remote write**, and a crash in the middle of one must neither lose it nor
send it twice. The order is fixed by the plan (4.3 S2, LED-4 R24 and 4.3a item
7) and by the schema's own guards:

  1. **The intent row, with the key.** `begin()` inserts one
     `remote_write_intents` row whose `key` is `bvh:<intent id>` and whose
     `body_hash` is the hash of the text that will carry the key. The row is
     the **exclusive claim**: a second writer with the same key inserts
     nothing, sends nothing, and is told who holds it. A claim left behind by a
     crash is taken over only when a reconcile has proved that no object with
     the key exists.
  2. **The write, with the key inside the remote object** (the last line of a
     comment or a PR body, the trailer of a commit). The intent moves to
     `WRITTEN` **before** the adapter is called, and the remote-write lease is
     read again inside that same transaction and once more immediately before
     the call: a write without a live lease is refused, and so is one whose
     lease ended between the two.
  3. **The read-back, then the result, then `CONFIRMED`.** The adapter's answer
     is never taken on trust: the object is looked up by its key. Found and
     equal → the result row says `LANDED` (the result is written **before** the
     intent is closed, in the same transaction, and success is returned only
     after `COMMIT`). Missing → the answer is in doubt: the result says
     `OUTCOME_UNKNOWN` and the intent stays open, because "the adapter said
     written" is not an observation (the M07 stub). A lost reply, an unreadable
     answer or an adapter error after the call is the same doubt.
  4. **Reconcile by key.** `reconcile()` looks every open intent up at the
     remote: found → `LANDED` and `CONFIRMED` (one row, updated in place with a
     rising `reconcile_seq`); not found → `NOT_FOUND`, and the intent may be
     written again. An answer that cannot be read leaves it open and says so.
  5. **Drift.** An object carrying a `bvh:` key with no intent row was written
     by something that is not this path (a raw tool); `drift()` flags it as
     unattributed. An object whose key does belong to an intent is not flagged.

Two rules this module cannot bend:

  * **The adapter is gated.** `send()`/`reconcile()`/`drift()` take the adapter
    only through `OutboundGate.gated_tracker(...)` or `gated_code_host(...)`;
    a raw adapter is refused (`policy_refused`), because a write that skips the
    gate skips the incident check and the project's `data_policy`.
  * **Every fact a write depends on is read again inside its transaction**: the
    intent's state and the lease, under one `BEGIN IMMEDIATE`; a busy store is
    `lock_held`, and every sqlite3 error is a documented refusal.

The store is opened through `state_schema.open_control` and its two tables are
required, so a store of another shape refuses instead of reading as "no
writes". Nothing here is a second store: `remote_write_intents`,
`remote_write_results`, `state_schema`'s vocabularies and its guards are the
schema's, and the lease is `core/lease_store.py`'s.

Stdlib only, Python 3.10.
"""
import contextlib
import hashlib
import os
import sqlite3
import sys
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
TRANSITIONS = schema.REMOTE_WRITE_TRANSITIONS
KINDS = schema.REMOTE_WRITE_KINDS
OUTCOMES = schema.REMOTE_WRITE_OUTCOMES

# Where the key sits in the remote object (4.3a item 7).
KEY_PLACEMENTS = ("comment:last-line", "body:last-line", "pr:last-line",
                  "commit:trailer", "check:summary-last-line")

OPEN_STATES = ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def wall_clock():
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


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
    """A remote object carrying a `bvh:` key that no intent row owns."""
    key: str
    remote_id: str
    kind: str
    why: str


class WriteOutcome(NamedTuple):
    """What one `send()` or `reconcile()` did."""
    intent: Intent
    result: Optional[Result]
    sent: bool
    why: str


def _text(value, call, name, allow_empty=False):
    if not isinstance(value, str):
        raise RemoteWriteRefused(call, ifc.ARGUMENT_MISSING,
                                 f"{name} must be text, not {type(value).__name__}")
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


def body_hash(body):
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


class RemoteWriter:
    """The intent/result store and the write sequence, on `control.db`."""

    def __init__(self, path, *, lane, policy, scanner=None, clock=None,
                 lease_store=None, gate=None, owner_id=None, created_by=None,
                 scan_timeout=10.0):
        self.path = Path(path)
        self.lane = _text(lane, "start", "lane")
        self.owner_id = _text(owner_id or created_by or lane, "start",
                              "owner id")
        self.created_by = _text(created_by or lane, "start", "created_by")
        self._clock = clock or wall_clock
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

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _now(self):
        return str(self._clock())

    def _require_open(self, call):
        if self._conn is None:
            raise RemoteWriteRefused(call, ifc.SCHEMA_REFUSED,
                                     "the store is closed")

    @contextlib.contextmanager
    def _writing(self, call):
        """One short transaction; a busy store is `lock_held`, never a raw error."""
        self._require_open(call)
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if _is_locked(exc):
                raise RemoteWriteRefused(call, ifc.LOCK_HELD,
                                         f"the store is held: {exc}") from None
            raise RemoteWriteRefused(call, ifc.SCHEMA_REFUSED,
                                     f"{type(exc).__name__}: {exc}") from None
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
                if _is_locked(exc):
                    raise RemoteWriteRefused(call, ifc.LOCK_HELD,
                                             f"the store is held: {exc}") from None
                raise RemoteWriteRefused(call, ifc.SCHEMA_REFUSED,
                                         f"{type(exc).__name__}: {exc}") from None

    # -- reads -------------------------------------------------------------
    @staticmethod
    def _intent(row):
        return Intent(
            intent_id=row["intent_id"], key=row["key"], kind=row["kind"],
            state=row["state"], target=row["target"],
            key_placement=row["key_placement"], ticket_key=row["ticket_key"],
            run_id=row["run_id"], body_hash=row["body_hash"],
            body_ref=row["body_ref"], created_by=row["created_by"],
            created_at=row["created_at"])

    @staticmethod
    def _result(row):
        if row is None:
            return None
        return Result(
            intent_id=row["intent_id"], outcome=row["outcome"],
            remote_id=row["remote_id"], remote_url=row["remote_url"],
            read_back=row["read_back"], body_hash=row["body_hash"],
            written_at=row["written_at"], confirmed_at=row["confirmed_at"],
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
        row = self._conn.execute(
            "SELECT * FROM remote_write_results WHERE intent_id=?",
            (intent_id,)).fetchone()
        return self._result(row)

    def results(self):
        self._require_open("results")
        rows = self._conn.execute(
            "SELECT * FROM remote_write_results ORDER BY intent_id").fetchall()
        return [self._result(row) for row in rows]

    def intents(self, state=None):
        self._require_open("intents")
        if state is None:
            rows = self._conn.execute(
                "SELECT * FROM remote_write_intents ORDER BY created_at, "
                "intent_id").fetchall()
        else:
            if state not in INTENT_STATES:
                raise RemoteWriteRefused("intents", ifc.ARGUMENT_MISSING,
                                         f"{state!r} is not an intent state")
            rows = self._conn.execute(
                "SELECT * FROM remote_write_intents WHERE state=? ORDER BY "
                "created_at, intent_id", (state,)).fetchall()
        return [self._intent(row) for row in rows]

    def pending(self):
        """Every intent that is not closed: INTENDED, WRITTEN, OUTCOME_UNKNOWN.

        A landed result with no CONFIRMED state is a crash at exactly that
        point, so it is pending too: reconcile confirms it from its own result.
        """
        return [intent for intent in self.intents()
                if intent.state in OPEN_STATES]

    # -- the claim ---------------------------------------------------------
    def begin(self, kind, target, key=None, body="", ticket_key=None,
              run_id=None, key_placement="comment:last-line",
              created_by=None):
        """The intent row: one per key, and the claim to send it."""
        if kind not in KINDS:
            raise RemoteWriteRefused("begin", ifc.ARGUMENT_MISSING,
                                     f"{kind!r} is not a remote-write kind")
        target = _text(target, "begin", "target")
        body = _text(body, "begin", "body", allow_empty=True)
        if key_placement not in KEY_PLACEMENTS:
            raise RemoteWriteRefused("begin", ifc.ARGUMENT_MISSING,
                                     f"{key_placement!r} is not a key placement")
        if key is not None:
            key = _text(key, "begin", "key")
            if not key.startswith(KEY_PREFIX):
                raise RemoteWriteRefused("begin", ifc.INTENT_KEY_REQUIRED,
                                         f"a key is {KEY_PREFIX}<intent id>")
            if len(key) == len(KEY_PREFIX):
                raise RemoteWriteRefused("begin", ifc.INTENT_KEY_REQUIRED,
                                         "the key has no intent id in it")
        intent_id = key[len(KEY_PREFIX):] if key else "rw-" + uuid.uuid4().hex
        key = key or KEY_PREFIX + intent_id
        intent = Intent(
            intent_id=intent_id, key=key, kind=kind, state="INTENDED",
            target=target, key_placement=key_placement, ticket_key=ticket_key,
            run_id=run_id, body_hash=body_hash(body), body_ref=None,
            created_by=_text(created_by or self.created_by, "begin",
                             "created_by"),
            created_at=self._now())
        with self._writing("begin") as conn:
            try:
                conn.execute(
                    "INSERT INTO remote_write_intents(intent_id, key, kind, "
                    "state, target, key_placement, ticket_key, run_id, "
                    "body_hash, body_ref, created_by, created_at) "
                    "VALUES(?, ?, ?, 'INTENDED', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (intent.intent_id, intent.key, intent.kind, intent.target,
                     intent.key_placement, intent.ticket_key, intent.run_id,
                     intent.body_hash, intent.body_ref, intent.created_by,
                     intent.created_at))
            except sqlite3.IntegrityError as exc:
                # The key is taken: either the unique key or the guard trigger
                # that refuses an insert beside a CONFIRMED/ABANDONED intent.
                row = conn.execute(
                    "SELECT * FROM remote_write_intents WHERE key=?",
                    (key,)).fetchone()
                if row is None:
                    raise RemoteWriteRefused(
                        "begin", ifc.ILLEGAL_TRANSITION,
                        f"the key {key} was taken and cannot be read") from None
                held = self._intent(row)
                result = self._result(conn.execute(
                    "SELECT * FROM remote_write_results WHERE intent_id=?",
                    (held.intent_id,)).fetchone())
                # "not found = written again": a claim whose only result is
                # NOT_FOUND may be taken over, by anyone.
                claimable = (held.state == "WRITTEN" and result is not None
                             and result.outcome == "NOT_FOUND")
                return held, claimable
            return intent, True

    # -- the lease ---------------------------------------------------------
    def _held_lease(self, repo):
        for lease in self._leases.held(scope=repo):
            if lease.kind != "remote_write":
                continue
            if lease.ends_at and str(lease.ends_at) <= self._now():
                continue          # expired is a fact about ends_at
            return lease
        return None

    def _require_lease(self, repo, call="claim"):
        repo = _text(repo, call, "repo")
        lease = self._held_lease(repo)
        if lease is None:
            raise RemoteWriteRefused(
                call, ifc.LEASE_NOT_HELD,
                f"no live remote-write lease for {repo}: a write without one "
                f"is refused")
        if lease.owner_id != self.owner_id:
            raise RemoteWriteRefused(
                call, ifc.LEASE_HELD,
                f"{repo} is held by {lease.owner_id!r}, not {self.owner_id!r}")
        return lease

    def take_lease(self, repo, *, ttl_seconds=60, processes=()):
        """Acquire the one remote-write lease for a repo (STO-2)."""
        return self._leases.acquire_remote_write(
            repo, self.owner_id, tuple(processes), ttl_seconds)

    # -- the states --------------------------------------------------------
    def claim(self, intent, *, repo):
        """`INTENDED` → `WRITTEN`, with the intent and the lease re-read inside."""
        if intent.state not in ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN"):
            raise RemoteWriteRefused(
                "claim", ifc.ILLEGAL_TRANSITION,
                f"the intent is {intent.state}; it cannot be written again")
        with self._writing("claim") as conn:
            row = conn.execute(
                "SELECT * FROM remote_write_intents WHERE intent_id=?",
                (intent.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("claim", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            state = row["state"]
            if state not in ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN"):
                raise RemoteWriteRefused(
                    "claim", ifc.ILLEGAL_TRANSITION,
                    f"the intent is {state} in the store")
            self._require_lease(repo, "claim")
            if state != "WRITTEN":
                conn.execute(
                    "UPDATE remote_write_intents SET state='WRITTEN' "
                    "WHERE intent_id=? AND state IN ('INTENDED', "
                    "'OUTCOME_UNKNOWN')", (intent.intent_id,))
                state = "WRITTEN"
        return intent._replace(state=state)

    def record(self, intent, *, outcome, remote_id=None, remote_url=None,
               read_back=None, written_at=None, reconcile_seq=None):
        """One result row per intent: written before the intent is closed."""
        if outcome not in OUTCOMES:
            raise RemoteWriteRefused("record", ifc.ARGUMENT_MISSING,
                                     f"{outcome!r} is not an outcome")
        now = self._now()
        with self._writing("record") as conn:
            row = conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (intent.intent_id,)).fetchone()
            if row is None:
                seq = 0 if reconcile_seq is None else int(reconcile_seq)
                conn.execute(
                    "INSERT INTO remote_write_results(intent_id, outcome, "
                    "remote_id, remote_url, read_back, body_hash, written_at, "
                    "confirmed_at, reconcile_seq) VALUES(?, ?, ?, ?, ?, ?, ?, "
                    "NULL, ?)",
                    (intent.intent_id, outcome, remote_id, remote_url,
                     read_back, intent.body_hash, written_at or now, seq))
            else:
                seq = (int(row["reconcile_seq"] or 0) + 1
                       if reconcile_seq is None else int(reconcile_seq))
                conn.execute(
                    "UPDATE remote_write_results SET outcome=?, remote_id=?, "
                    "remote_url=?, read_back=?, body_hash=?, written_at=?, "
                    "reconcile_seq=? WHERE intent_id=?",
                    (outcome, remote_id, remote_url, read_back,
                     intent.body_hash, written_at or row["written_at"] or now,
                     seq, intent.intent_id))
            saved = self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (intent.intent_id,)).fetchone())
        return saved

    def confirm(self, intent, result=None):
        """Close the intent on a landed result: the result first, then the door."""
        if result is None:
            result = self.result(intent.intent_id)
        if result is None or result.outcome != "LANDED":
            raise RemoteWriteRefused(
                "confirm", ifc.ARGUMENT_MISSING,
                "an intent is confirmed only on a LANDED result")
        now = self._now()
        with self._writing("confirm") as conn:
            row = conn.execute(
                "SELECT state FROM remote_write_intents WHERE intent_id=?",
                (intent.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("confirm", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            if row["state"] not in ("WRITTEN", "OUTCOME_UNKNOWN"):
                raise RemoteWriteRefused(
                    "confirm", ifc.ILLEGAL_TRANSITION,
                    f"the intent is {row['state']}; it cannot be confirmed")
            conn.execute(
                "UPDATE remote_write_results SET confirmed_at=? "
                "WHERE intent_id=?", (now, intent.intent_id))
            conn.execute(
                "UPDATE remote_write_intents SET state='CONFIRMED' "
                "WHERE intent_id=?", (intent.intent_id,))
        return intent._replace(state="CONFIRMED")

    def doubt(self, intent, why="the outcome is unknown"):
        """Leave the intent open: the plan's OUTCOME_UNKNOWN, never a pass."""
        with self._writing("doubt") as conn:
            row = conn.execute(
                "SELECT state FROM remote_write_intents WHERE intent_id=?",
                (intent.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("doubt", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            if row["state"] in ("CONFIRMED", "ABANDONED"):
                raise RemoteWriteRefused(
                    "doubt", ifc.ILLEGAL_TRANSITION,
                    f"the intent is {row['state']}")
            conn.execute(
                "UPDATE remote_write_intents SET state='OUTCOME_UNKNOWN' "
                "WHERE intent_id=?", (intent.intent_id,))
        return intent._replace(state="OUTCOME_UNKNOWN")

    # -- the write ---------------------------------------------------------
    @staticmethod
    def _require_gated(adapter):
        if not isinstance(adapter, (outbound_gate.GatedTrackerAdapter,
                                    outbound_gate.GatedCodeHost)):
            raise RemoteWriteRefused(
                "send", ifc.POLICY_REFUSED,
                "an adapter is used through OutboundGate.gated_tracker(...) or "
                "gated_code_host(...); a raw adapter skips the incident check "
                "and the data_policy")

    def send(self, adapter, call, *, kind, target, repo, body="", key=None,
             ticket_key=None, run_id=None, key_placement="comment:last-line",
             ttl_seconds=60, processes=(), take_lease=True):
        """Intent, claim, the gated call, the read-back, the result, CONFIRMED."""
        self._require_gated(adapter)
        intent, claimed = self.begin(kind, target, key=key, body=body,
                                     ticket_key=ticket_key, run_id=run_id,
                                     key_placement=key_placement)
        if not claimed:
            return WriteOutcome(intent, self.result(intent.intent_id), False,
                                "another writer holds this key; nothing sent")
        if take_lease and self._held_lease(repo) is None:
            self.take_lease(repo, ttl_seconds=ttl_seconds, processes=processes)
        intent = self.claim(intent, repo=repo)
        self._require_lease(repo, "send")     # the last look before the call
        try:
            delivery = call(adapter, intent.key)
        except ifc.InterfaceRefused as exc:
            if exc.code in (ifc.ADAPTER_UNKNOWN, ifc.ADAPTER_REFUSED):
                result = self.record(intent, outcome="OUTCOME_UNKNOWN")
                intent = self.doubt(intent)
                return WriteOutcome(intent, result, True,
                                    f"the adapter could not answer ({exc.code}); "
                                    f"in doubt, reconcile by key")
            result = self.record(intent, outcome="REFUSED")
            with self._writing("send") as conn:
                conn.execute(
                    "UPDATE remote_write_intents SET state='ABANDONED' "
                    "WHERE intent_id=? AND state='WRITTEN'",
                    (intent.intent_id,))
            return WriteOutcome(intent._replace(state="ABANDONED"), result,
                                False, f"the adapter refused ({exc.code})")
        except Exception as exc:   # a lost or broken reply is doubt, not a pass
            result = self.record(intent, outcome="OUTCOME_UNKNOWN")
            intent = self.doubt(intent)
            return WriteOutcome(intent, result, True,
                                f"the write is in doubt ({type(exc).__name__}); "
                                f"reconcile by key")
        return self._settle(adapter, intent, delivery, call="send")

    def _settle(self, adapter, intent, delivery, call):
        """Read the object back by key, then the result, then CONFIRMED."""
        try:
            found = adapter.lookup_by_key(intent.key)
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.KEY_LOOKUP_MISSING:
                result = self.record(intent, outcome="OUTCOME_UNKNOWN")
                intent = self.doubt(intent)
                return WriteOutcome(
                    intent, result, True,
                    "the adapter said written but the key is not at the "
                    "remote; in doubt, reconcile by key")
            result = self.record(intent, outcome="OUTCOME_UNKNOWN")
            intent = self.doubt(intent)
            return WriteOutcome(intent, result, True,
                                f"the read-back could not be made ({exc.code}); "
                                f"in doubt")
        remote_id = getattr(found, "remote_id", None)
        result = self.record(intent, outcome="LANDED", remote_id=remote_id,
                             read_back=getattr(found, "body_hash", None) or
                             getattr(delivery, "read_back", None))
        intent = self.confirm(intent, result)
        return WriteOutcome(intent, result, True, "landed and confirmed")

    # -- reconcile ---------------------------------------------------------
    def reconcile(self, adapter, keys=None):
        """Look every open intent up by its key and settle it, or say why not."""
        self._require_gated(adapter)
        targets = []
        for intent in self.pending():
            if keys is not None and intent.key not in keys:
                continue
            targets.append(intent)
        out = []
        for intent in targets:
            try:
                found = adapter.lookup_by_key(intent.key)
            except ifc.InterfaceRefused as exc:
                if exc.code == ifc.KEY_LOOKUP_MISSING:
                    result = self.record(intent, outcome="NOT_FOUND")
                    with self._writing("reconcile") as conn:
                        conn.execute(
                            "UPDATE remote_write_intents SET state='WRITTEN' "
                            "WHERE intent_id=? AND state IN ('INTENDED', "
                            "'OUTCOME_UNKNOWN')", (intent.intent_id,))
                    out.append(WriteOutcome(
                        intent._replace(state="WRITTEN"), result, False,
                        "not found at the remote; the write may be repeated"))
                    continue
                out.append(WriteOutcome(
                    intent, self.result(intent.intent_id), False,
                    f"the lookup could not be made ({exc.code}); the intent "
                    f"stays in doubt"))
                continue
            result = self.record(intent, outcome="LANDED",
                                 remote_id=getattr(found, "remote_id", None),
                                 read_back=getattr(found, "body_hash", None))
            confirmed = self.confirm(intent, result)
            out.append(WriteOutcome(confirmed, result, False,
                                    "landed at the remote; confirmed"))
        return out

    # -- drift -------------------------------------------------------------
    def drift(self, adapter, ticket_key):
        """Remote objects carrying a `bvh:` key that no intent row owns."""
        self._require_gated(adapter)
        findings = []
        for comment in adapter.read_comments(ticket_key):
            key = getattr(comment, "key", None)
            if not key or not isinstance(key, str) or \
                    not key.startswith(KEY_PREFIX):
                continue
            if self.intent_by_key(key) is None:
                findings.append(Drift(
                    key=key, remote_id=str(getattr(comment, "comment_id", "")),
                    kind="comment",
                    why="the object carries a key with no intent row: written "
                        "outside this path (a raw tool)"))
        return findings
