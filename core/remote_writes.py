#!/usr/bin/env python3
"""remote_writes — LED-4: own lease, one attempt, one lookup, one row.

The module is a small state machine around two tables (`remote_write_intents`,
`remote_write_results`) and the repo's remote-write lease. The full rules are in
`docs/steps/S2-P03.md`; the invariants the code holds are:

  * every send and every reconcile takes its **own** lease (owner id = lane, pid,
    creation time, a random part) and never uses a lease it did not take in that
    call; a live lease of anybody else, the same lane included, is `lease_held`;
  * before the call one transaction sets `WRITTEN` and a result row
    `OUTCOME_UNKNOWN` (attempt number, no return mark yet); the return mark
    (`written_at`) is set when the call has returned, in whatever way;
  * only a lookup decides: one object with the same key, the kind the write's
    table expects, and the same content hash is `LANDED` then `CONFIRMED`; other
    content is doubt; more than one is doubt as a duplicate; any lookup failure
    is doubt; `NOT_FOUND` needs the lease, the return mark older than
    `settle_seconds` and two lookups ten seconds apart;
  * one table (`KIND_TABLE`) says which `Found.kind` each write kind of the
    frozen vocabulary reports and whether the comment listing decides;
  * a repeat starts only from `NOT_FOUND`, through the claim again;
  * an attempt is withdrawn only when **no adapter method was entered** (the
    inner adapter below the gate records that), and a gate refusal is such a
    case; every other failure is doubt;
  * after the adapter was entered `send()` never raises: it returns the stored
    state;
  * success is returned only after `COMMIT`, and every sqlite3 or adapter error
    is a documented refusal;
  * the adapter is used only through `OutboundGate.gated_tracker(...)` /
    `gated_code_host(...)`, and the writer reads the same gate's inner adapter
    to watch entry.

Stdlib only, Python 3.10.
"""
import contextlib
import hashlib
import math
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
KINDS = schema.REMOTE_WRITE_KINDS
OPEN_STATES = ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SETTLE_SECONDS = 120
SETTLE_MINIMUM = 30
SETTLE_GAP_SECONDS = 10
RELEASE_ATTEMPTS = 5
NOT_COMPARED = "content not compared"

# The one table: per write kind of the frozen vocabulary, the `Found.kind` the
# remote reports and whether the comment listing decides (duplicates). A page, a
# prompt and an anchor post are comments on the tracker (plan 4.3 "Pages: a
# comment that mentions you"); a custody export lands in the custody store and
# reports its own kind. A kind the table does not know cannot confirm.
KIND_TABLE = {
    "comment": ("comment", True),
    "plan_publish": ("plan", False),
    "pr_open": ("pr", False),
    "pr_merge": ("merge", False),
    "prompt": ("comment", True),
    "approval": ("approval", False),
    "push": ("branch", False),
    "status_write": ("check", False),
    "anchor_post": ("comment", True),
    "custody_export": ("custody", False),
    "page": ("comment", True),
}
assert set(KIND_TABLE) == set(KINDS), "the table covers the frozen vocabulary"


REFUSALS = set(ifc.CODES) | set(outbound_gate.CODES)


class RemoteWriteRefused(RuntimeError):
    """A documented refusal: a code from the interface's or the gate's list."""

    def __init__(self, call, code, detail=None):
        if code not in REFUSALS:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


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


def _locked(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def body_with_key(body, key, placement="comment:last-line"):
    body = body or ""
    if placement == "commit:trailer":
        return body.rstrip("\n") + "\n\nBvh-Intent: " + key
    return body.rstrip("\n") + ("\n" if body.strip() else "") + key


def body_hash(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


class _Probe:
    """The inner adapter below the gate: it records that a method was entered."""

    def __init__(self, inner, entered):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "entered", entered)

    def __getattr__(self, name):
        attribute = getattr(object.__getattribute__(self, "_inner"), name)
        if not callable(attribute) or name.startswith("_"):
            return attribute

        def call(*args, **kwargs):
            object.__getattribute__(self, "entered").append(name)
            return attribute(*args, **kwargs)

        return call


class RemoteWriter:
    def __init__(self, path, *, lane, policy, repo, bot_account=None,
                 settle_seconds=SETTLE_SECONDS, scanner=None, clock=None,
                 sleep=None, processes=None, lease_store=None, gate=None,
                 owner_id=None, created_by=None, scan_timeout=10.0):
        self.path = Path(path)
        self.lane = _text(lane, "start", "lane")
        self.repo = _text(repo, "start", "repo")
        self.bot_account = bot_account
        if isinstance(settle_seconds, bool) or not isinstance(
                settle_seconds, (int, float)):
            raise RemoteWriteRefused("start", ifc.ARGUMENT_MISSING,
                                     "settle_seconds must be a number")
        if not math.isfinite(float(settle_seconds)) or \
                settle_seconds < SETTLE_MINIMUM:
            raise RemoteWriteRefused(
                "start", ifc.ARGUMENT_MISSING,
                f"settle_seconds must be a finite number of at least "
                f"{SETTLE_MINIMUM}")
        self.settle_seconds = float(settle_seconds)
        self.created_by = _text(created_by or lane, "start", "created_by")
        self._base_owner = _text(owner_id or lane, "start", "owner id")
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
        self._leftover = []
        self._leftover_owner = {}

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _now(self):
        return _iso(self._clock())

    @contextlib.contextmanager
    def _writing(self, call):
        if self._conn is None:
            raise RemoteWriteRefused(call, ifc.SCHEMA_REFUSED,
                                     "the store is closed")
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
        if _locked(exc):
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
                      remote_id=row["remote_id"], read_back=row["read_back"],
                      body_hash=row["body_hash"],
                      written_at=row["written_at"],
                      confirmed_at=row["confirmed_at"],
                      reconcile_seq=row["reconcile_seq"])

    def _require_open(self, call):
        if self._conn is None:
            raise RemoteWriteRefused(call, ifc.SCHEMA_REFUSED,
                                     "the store is closed")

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
            sql += " WHERE state=?"
            args = (state,)
        return [self._intent(row) for row in self._conn.execute(
            sql + " ORDER BY created_at, intent_id", args).fetchall()]

    def pending(self):
        return [intent for intent in self.intents()
                if intent.state in OPEN_STATES]

    # -- the own lease -----------------------------------------------------
    def _owner(self):
        """An owner id of this call: lane, pid, creation time, a random part."""
        ident = self._processes[0]
        return "%s/%s/%s/%s" % (self._base_owner, ident.pid,
                                ident.created_at, uuid.uuid4().hex[:8])

    def _release_own_leftovers(self):
        for lease_id in list(self._leftover):
            for _attempt in range(RELEASE_ATTEMPTS):
                try:
                    self._leases.release(lease_id, self._leftover_owner[lease_id],
                                         "left over from an earlier call")
                except ifc.InterfaceRefused as exc:
                    if _locked(exc) or exc.code == ifc.LOCK_HELD:
                        self._sleep(0.2)
                        continue
                break
            else:
                continue
            self._leftover.remove(lease_id)
            self._leftover_owner.pop(lease_id, None)

    @contextlib.contextmanager
    def holding(self, ttl_seconds=60):
        """Take this call's own lease, or refuse; release it afterwards."""
        self._release_own_leftovers()
        owner = self._owner()
        for lease in self._leases.held(scope=self.repo):
            if lease.kind != "remote_write":
                continue
            if str(lease.ends_at) > self._now() and lease.owner_id != owner:
                raise RemoteWriteRefused(
                    "lease", ifc.LEASE_HELD,
                    f"{self.repo} is held by {lease.owner_id!r} until "
                    f"{lease.ends_at}")
            try:
                self._leases.reclaim(lease.lease_id, ())
            except ifc.InterfaceRefused as exc:
                raise RemoteWriteRefused(
                    "lease", ifc.LEASE_HELD,
                    f"an expired lease of {lease.owner_id!r} is still live "
                    f"({exc.code})") from None
        try:
            lease = self._leases.acquire_remote_write(
                self.repo, owner, self._processes, ttl_seconds)
        except ifc.InterfaceRefused as exc:
            code = exc.code if exc.code in (ifc.LEASE_HELD, ifc.LEASE_INVALID,
                                            ifc.LOCK_HELD) else ifc.LEASE_HELD
            raise RemoteWriteRefused("lease", code,
                                     f"the repo's lease was not taken "
                                     f"({exc.code})") from None
        try:
            yield lease
        finally:
            for _attempt in range(RELEASE_ATTEMPTS):
                try:
                    self._leases.release(lease.lease_id, owner,
                                         "the write path is done")
                except ifc.InterfaceRefused as exc:
                    if _locked(exc) or exc.code == ifc.LOCK_HELD:
                        self._sleep(0.2)
                        continue
                except Exception:
                    pass
                break
            else:
                self._leftover.append(lease.lease_id)
                self._leftover_owner[lease.lease_id] = owner

    def _require_lease(self, call):
        owner = getattr(self, "_held_owner", None)
        for lease in self._leases.held(scope=self.repo):
            if lease.kind != "remote_write":
                continue
            if owner is not None and lease.owner_id == owner:
                if str(lease.ends_at) <= self._now():
                    raise RemoteWriteRefused(
                        call, ifc.LEASE_NOT_HELD,
                        f"this call's lease has ended; nothing is written")
                return lease
        raise RemoteWriteRefused(call, ifc.LEASE_NOT_HELD,
                                 f"this call holds no live lease for {self.repo}")

    # -- the key and the attempt -------------------------------------------
    def begin(self, adapter, kind, target, body="", key=None, ticket_key=None,
              run_id=None, key_placement="comment:last-line", created_by=None):
        self._require_gated(adapter, "begin")
        if kind not in KINDS:
            raise RemoteWriteRefused("begin", ifc.ARGUMENT_MISSING,
                                     f"{kind!r} is not a remote-write kind")
        target = _text(target, "begin", "target")
        body = _text(body, "begin", "body", allow_empty=True)
        if key is not None:
            key = _text(key, "begin", "key")
            if not key.startswith(KEY_PREFIX) or len(key) == len(KEY_PREFIX):
                raise RemoteWriteRefused("begin", ifc.INTENT_KEY_REQUIRED,
                                         f"a key is {KEY_PREFIX}<intent id>")
        intent_id = key[len(KEY_PREFIX):] if key else "rw-" + uuid.uuid4().hex
        key = key or KEY_PREFIX + intent_id
        candidate = Intent(
            intent_id=intent_id, key=key, kind=kind, state="INTENDED",
            target=target, key_placement=key_placement, ticket_key=ticket_key,
            run_id=run_id, body_hash=body_hash(body_with_key(
                body, key, key_placement)), body_ref=None,
            created_by=_text(created_by or self.created_by, "begin",
                             "created_by"), created_at=self._now())
        with self._writing("begin") as conn:
            stored = conn.execute(
                "SELECT * FROM remote_write_intents WHERE key=?",
                (key,)).fetchone()
            if stored is not None:
                held = self._intent(stored)
                result = self._result(conn.execute(
                    "SELECT * FROM remote_write_results WHERE intent_id=?",
                    (held.intent_id,)).fetchone())
                if (held.body_hash, held.kind, held.target) != (
                        candidate.body_hash, candidate.kind, candidate.target):
                    raise RemoteWriteRefused(
                        "begin", ifc.REQUEST_ID_REUSED,
                        f"the key {key} carries another write (kind "
                        f"{held.kind!r}, target {held.target!r}); nothing is "
                        f"sent")
                if held.state == "CONFIRMED":
                    return held, "confirmed", result
                if held.state == "INTENDED" and result is None:
                    return held, "retry", None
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

    def claim(self, intent, lease):
        """One attempt, marked before the call; no return mark yet."""
        with self._writing("claim") as conn:
            row = conn.execute("SELECT * FROM remote_write_intents "
                               "WHERE intent_id=?",
                               (intent.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("claim", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            state = row["state"]
            attempt = 0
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
            held = conn.execute("SELECT 1 FROM remote_write_results WHERE "
                                "intent_id=?", (intent.intent_id,)).fetchone()
            if held is None:
                conn.execute(
                    "INSERT INTO remote_write_results(intent_id, outcome, "
                    "remote_id, read_back, body_hash, written_at, confirmed_at,"
                    " reconcile_seq) VALUES(?, 'OUTCOME_UNKNOWN', NULL, NULL, ?,"
                    " NULL, NULL, ?)",
                    (intent.intent_id, intent.body_hash, attempt))
            else:
                conn.execute(
                    "UPDATE remote_write_results SET outcome='OUTCOME_UNKNOWN',"
                    " remote_id=NULL, read_back=NULL, written_at=NULL, "
                    "confirmed_at=NULL, reconcile_seq=? WHERE intent_id=?",
                    (attempt, intent.intent_id))
            conn.execute("UPDATE remote_write_intents SET body_ref=? "
                         "WHERE intent_id=?",
                         ("lease:" + str(getattr(lease, "lease_id", "")),
                          intent.intent_id))
        return intent._replace(state="WRITTEN")

    def _returned(self, intent, outcome="OUTCOME_UNKNOWN", remote_id=None,
                  read_back=None):
        """The call returned, in whatever way: the mark is set, and success is
        returned only after COMMIT. A result row is created when the attempt
        never claimed one (a kill between `begin` and `claim`)."""
        with self._writing("returned") as conn:
            present = conn.execute(
                "SELECT 1 FROM remote_write_results WHERE intent_id=?",
                (intent.intent_id,)).fetchone()
            if present is None:
                conn.execute(
                    "INSERT INTO remote_write_results(intent_id, outcome, "
                    "remote_id, read_back, body_hash, written_at, confirmed_at,"
                    " reconcile_seq) VALUES(?, ?, ?, ?, ?, ?, NULL, 1)",
                    (intent.intent_id, outcome, remote_id, read_back,
                     intent.body_hash, self._now()))
            else:
                conn.execute(
                    "UPDATE remote_write_results SET outcome=?, remote_id=?, "
                    "read_back=?, written_at=? WHERE intent_id=?",
                    (outcome, remote_id, read_back, self._now(),
                     intent.intent_id))
            return self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (intent.intent_id,)).fetchone())

    def _doubt(self, intent, why, result=None, state="OUTCOME_UNKNOWN"):
        if result is None:
            result = self.result(intent.intent_id)
        with self._writing("doubt") as conn:
            conn.execute("UPDATE remote_write_intents SET state=? WHERE "
                         "intent_id=? AND state IN ('INTENDED', 'WRITTEN', "
                         "'OUTCOME_UNKNOWN')", (state, intent.intent_id))
        return WriteOutcome(intent._replace(state=state), result, False, why)

    # -- the lookup decides -------------------------------------------------
    @staticmethod
    def _require_gated(adapter, call):
        if not isinstance(adapter, (outbound_gate.GatedTrackerAdapter,
                                    outbound_gate.GatedCodeHost)):
            raise RemoteWriteRefused(
                call, ifc.POLICY_REFUSED,
                "an adapter is used through OutboundGate.gated_tracker(...) or "
                "gated_code_host(...)")

    @staticmethod
    def _watch(adapter, call):
        """The same gate, with the inner adapter probed below it."""
        gate = getattr(adapter, "_gate", None)
        inner = getattr(adapter, "_inner", None)
        if gate is None or inner is None:
            raise RemoteWriteRefused(
                call, ifc.POLICY_REFUSED,
                "the adapter cannot be watched below its gate; it is not used")
        entered = []
        if isinstance(adapter, outbound_gate.GatedCodeHost):
            return gate.gated_code_host(_Probe(inner, entered)), entered
        return gate.gated_tracker(_Probe(inner, entered)), entered

    def _listing(self, adapter, intent):
        expected, uses_listing = KIND_TABLE[intent.kind]
        if not uses_listing:
            return []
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

    def settle(self, adapter, intent, lease):
        """One intent, one lookup: LANDED/CONFIRMED, NOT_FOUND, or doubt."""
        self._require_gated(adapter, "settle")
        stored = self.intent(intent.intent_id)
        if stored is None:
            raise RemoteWriteRefused("settle", ifc.ARGUMENT_MISSING,
                                     "the intent row is gone")
        if stored.state == "CONFIRMED":
            return WriteOutcome(stored, self.result(stored.intent_id), False,
                                "already confirmed")
        current = self.result(stored.intent_id)
        expected, uses_listing = KIND_TABLE[stored.kind]
        listing = self._listing(adapter, stored)
        if uses_listing and listing is None:
            return self._doubt(stored, "the listing failed: in doubt, never "
                                       "confirmed", current)
        if listing is not None and len(listing) > 1:
            return self._doubt(stored, f"{len(listing)} objects carry "
                                       f"{stored.key}: duplicate, in doubt",
                               current)
        try:
            found = adapter.lookup_by_key(stored.key)
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.KEY_LOOKUP_MISSING:
                return self._not_found(adapter, stored, lease, current)
            return self._doubt(stored, f"the lookup answered {exc.code}: in "
                                       f"doubt", current)
        except Exception:
            return self._doubt(stored, "the lookup failed: in doubt", current)
        if getattr(found, "key", None) != stored.key:
            return self._doubt(stored, "the lookup answered another key: in "
                                       "doubt", current)
        if getattr(found, "kind", None) != expected:
            return self._doubt(
                stored, f"the remote kind is "
                        f"{getattr(found, 'kind', None)!r}, not {expected!r}: "
                        f"in doubt", current)
        remote_hash = getattr(found, "body_hash", None)
        if remote_hash and remote_hash != stored.body_hash:
            return self._doubt(stored, "the content differs: in doubt, never "
                                       "repeated by itself", current)
        return self._land(stored, found, current,
                          NOT_COMPARED if not remote_hash else None)

    def _land(self, stored, found, current, note):
        with self._writing("settle") as conn:
            row = conn.execute("SELECT state FROM remote_write_intents WHERE "
                               "intent_id=?", (stored.intent_id,)).fetchone()
            if row is not None and row["state"] == "CONFIRMED":
                return WriteOutcome(stored._replace(state="CONFIRMED"),
                                    self.result(stored.intent_id), False,
                                    "already confirmed")
            conn.execute(
                "UPDATE remote_write_results SET outcome='LANDED', remote_id=?, "
                "read_back=?, body_hash=?, written_at=COALESCE(written_at, ?), "
                "confirmed_at=? WHERE intent_id=?",
                (getattr(found, "remote_id", None),
                 note or getattr(found, "body_hash", None), stored.body_hash,
                 self._now(), self._now(), stored.intent_id))
            conn.execute("UPDATE remote_write_intents SET state='CONFIRMED' "
                         "WHERE intent_id=?", (stored.intent_id,))
            landed = self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone())
        return WriteOutcome(stored._replace(state="CONFIRMED"), landed, False,
                            "landed and confirmed" + (f" ({note})" if note else ""))

    def _lease_process_lives(self, intent):
        """A *foreign* process recorded for the attempt's lease keeps it in doubt.

        The classification is the lease store's own (`liveness`: alive / dead /
        unreadable, with unreadable holding), never a second rule: a pid that
        has exited answers `OpenProcess` while a handle is still open, so a raw
        creation-time compare would call a killed writer alive. A reconciling
        process is never inside an earlier attempt's call, so its own identity
        neither blocks nor answers the question; a process it did not record —
        the slow writer of [other] — does.
        """
        if not intent.body_ref or not intent.body_ref.startswith("lease:"):
            return False
        mine = {(ident.pid, ident.created_at) for ident in self._processes}
        lease_id = intent.body_ref[len("lease:"):]
        rows = self._conn.execute(
            "SELECT pid, created_at FROM lease_processes WHERE lease_id=?",
            (lease_id,)).fetchall()
        for row in rows:
            if (row["pid"], row["created_at"]) in mine:
                continue
            try:
                state = self._leases.liveness(
                    ifc.ProcessIdentity(int(row["pid"]), row["created_at"]))
            except ifc.InterfaceRefused:
                return True
            if state in ("alive", "unreadable"):
                return True
        return False

    def _not_found(self, adapter, stored, lease, current):
        if self._lease_process_lives(stored):
            return self._doubt(stored, "a process of the attempt's lease lives: "
                                       "in doubt", current)
        if current is None or current.written_at is None:
            self._returned(stored)
            return self._doubt(stored, "the attempt never returned, so the mark "
                                       "is set now: in doubt",
                               self.result(stored.intent_id))
        age = self._clock() - _epoch(current.written_at)
        if age < self.settle_seconds:
            return self._doubt(stored, f"not found, but the call returned "
                                       f"{age:.0f}s ago, under "
                                       f"{self.settle_seconds:g}s: in doubt",
                               current)
        self._sleep(SETTLE_GAP_SECONDS)
        try:
            adapter.lookup_by_key(stored.key)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                return self._doubt(stored, f"the second lookup failed "
                                           f"({exc.code}): in doubt", current)
        except Exception:
            return self._doubt(stored, "the second lookup failed: in doubt",
                               current)
        else:
            return self._doubt(stored, "an object appeared between the two "
                                       "lookups: in doubt", current)
        self._require_lease("settle")
        with self._writing("not_found") as conn:
            row = conn.execute("SELECT state FROM remote_write_intents WHERE "
                               "intent_id=?",
                               (stored.intent_id,)).fetchone()
            if row is not None and row["state"] not in OPEN_STATES:
                return self._doubt(stored, "the intent closed while settling: "
                                           "in doubt", current)
            conn.execute("UPDATE remote_write_intents SET state='WRITTEN' "
                         "WHERE intent_id=?", (stored.intent_id,))
            present = conn.execute(
                "SELECT 1 FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone()
            if present is None:
                conn.execute(
                    "INSERT INTO remote_write_results(intent_id, outcome, "
                    "remote_id, read_back, body_hash, written_at, confirmed_at,"
                    " reconcile_seq) VALUES(?, 'NOT_FOUND', NULL, NULL, ?, ?, "
                    "NULL, 1)",
                    (stored.intent_id, stored.body_hash, self._now()))
            else:
                conn.execute("UPDATE remote_write_results SET "
                             "outcome='NOT_FOUND' WHERE intent_id=?",
                             (stored.intent_id,))
            gone = self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone())
        return WriteOutcome(stored._replace(state="WRITTEN"), gone, False,
                            "not found twice, after the settle window: the key "
                            "may be written again")

    # -- send and reconcile -------------------------------------------------
    def send(self, adapter, call, *, kind, target, body="", key=None,
             ticket_key=None, run_id=None, key_placement="comment:last-line",
             ttl_seconds=60):
        self._require_gated(adapter, "send")
        if not callable(call):
            raise RemoteWriteRefused("send", ifc.ARGUMENT_MISSING,
                                     "the call is not callable")
        with self.holding(ttl_seconds) as lease:
            self._held_owner = lease.owner_id
            try:
                intent, mode, result = self.begin(
                    adapter, kind, target, body=body, key=key,
                    ticket_key=ticket_key, run_id=run_id,
                    key_placement=key_placement)
                if mode == "confirmed":
                    return WriteOutcome(intent, result, False,
                                        "already confirmed; the stored result")
                if mode == "doubt":
                    return self.settle(adapter, intent, lease)
                intent = self.claim(intent, lease)
                watched, entered = self._watch(adapter, "send")
                try:
                    call(watched, intent.key)
                except BaseException as exc:
                    if entered:
                        return self._after(intent, lease, adapter,
                                           raised=type(exc).__name__)
                    self._withdraw(intent)
                    if isinstance(exc, outbound_gate.OutboundGateRefused):
                        raise RemoteWriteRefused(
                            "send", exc.code,
                            f"the gate refused the write ({exc.reason}); "
                            f"nothing left") from None
                    if isinstance(exc, RemoteWriteRefused):
                        raise
                    raise RemoteWriteRefused(
                        "send", ifc.ARGUMENT_MISSING,
                        f"nothing was entered: {type(exc).__name__}") from None
                return self._after(intent, lease, adapter)
            finally:
                self._held_owner = None

    def _after(self, intent, lease, adapter, raised=None):
        """The call returned: mark it, then the lookup decides — never raise."""
        note = f" (the call raised {raised})" if raised else ""
        try:
            self._returned(intent)
        except RemoteWriteRefused as exc:
            return self._doubt(intent, f"the return mark could not be written "
                                       f"({exc.code}): in doubt")
        try:
            outcome = self.settle(adapter, intent, lease)
        except Exception as exc:
            return self._doubt(intent, f"settling failed "
                                       f"({type(exc).__name__}): in doubt")
        return outcome._replace(sent=True, why=outcome.why + note)

    def _withdraw(self, intent):
        with self._writing("withdraw") as conn:
            conn.execute("DELETE FROM remote_write_results WHERE intent_id=?",
                         (intent.intent_id,))
            conn.execute("UPDATE remote_write_intents SET state='INTENDED', "
                         "body_ref=NULL WHERE intent_id=?",
                         (intent.intent_id,))
        return intent._replace(state="INTENDED")

    def reconcile(self, adapter, keys=None):
        self._require_gated(adapter, "reconcile")
        with self.holding() as lease:
            self._held_owner = lease.owner_id
            try:
                outcomes = []
                for intent in self.pending():
                    if keys is not None and intent.key not in keys:
                        continue
                    try:
                        outcomes.append(self.settle(adapter, intent, lease))
                    except RemoteWriteRefused as exc:
                        outcomes.append(WriteOutcome(
                            intent, self.result(intent.intent_id), False,
                            f"refused while settling ({exc.code}); the sweep "
                            f"goes on"))
                    except Exception as exc:
                        outcomes.append(WriteOutcome(
                            intent, self.result(intent.intent_id), False,
                            f"could not settle ({type(exc).__name__}); the "
                            f"sweep goes on"))
                return outcomes
            finally:
                self._held_owner = None

    # -- drift -------------------------------------------------------------
    def drift(self, adapter, ticket_key):
        self._require_gated(adapter, "drift")
        findings = []
        reader = getattr(adapter, "read_comments", None)
        if not callable(reader):
            return [Drift("", "", "listing:not-checked",
                          "the adapter cannot list its objects; nothing is "
                          "clean")]
        try:
            comments = reader(ticket_key)
        except Exception:
            return [Drift("", str(ticket_key), "listing:not-checked",
                          "the listing failed; nothing is clean")]
        if not isinstance(comments, list) or not comments:
            return [Drift("", str(ticket_key), "listing:not-checked",
                          "the listing is empty or not a list; nothing is "
                          "clean")]
        by_key = {}
        for comment in comments:
            key = getattr(comment, "key", None)
            remote_id = str(getattr(comment, "comment_id", ""))
            if not key:
                if self.bot_account is not None and \
                        getattr(comment, "author_id", None) == self.bot_account:
                    findings.append(Drift("", remote_id, "comment:no-key",
                                          "an object by the harness's own "
                                          "account without a key"))
                continue
            if isinstance(key, str) and key.startswith(KEY_PREFIX):
                by_key.setdefault(key, []).append(remote_id)
        for key, remote_ids in by_key.items():
            if len(remote_ids) > 1:
                findings.append(Drift(key, ",".join(remote_ids),
                                      "comment:duplicate",
                                      f"{len(remote_ids)} objects carry one key"))
            if self.intent_by_key(key) is None:
                findings.append(Drift(key, remote_ids[0], "comment:no-intent",
                                      "the object carries a key with no intent "
                                      "row: written outside this path"))
        return findings
