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
    frozen vocabulary reports — a status write is `check` on a code host and
    `transition` on a tracker — and whether the comment listing decides; a
    listing that shows the key while the lookup misses is doubt;
  * a repeat starts only from `NOT_FOUND`, through the claim again;
  * an attempt is withdrawn only when **no adapter method was entered** (the
    inner adapter below the gate records that), and a gate refusal is such a
    case; every other failure is doubt;
  * after the adapter was entered `send()` never raises: it returns the stored
    state, and the only withdrawal is the gate's own refusal before entry;
  * the attempts inside `call()` right now are kept in a lock-protected set, so
    a process whose thread is still in a call is not called dead;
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
import threading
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
#: The drift findings that mean the listing was NOT read. An empty listing is
#: read (an honest ticket with no comments) unless it contradicts a written row.
LISTING_UNREAD = ("listing:not-checked", "listing:emptied",
                  "comment:identity-unknown")
#: The findings that are **no answer** rather than an answer (LED-4#0): a listing
#: that failed, and an identity that could not be read. `listing:emptied` is
#: "not read" for `_drift` too, but it IS an answer — the tracker says the object
#: is gone — so a restored act is spent on it. `_check_restored` asks this one.
NOT_AN_ANSWER = ("listing:not-checked", "comment:identity-unknown")
#: Under one login the credential is the owner's own account: the drift cannot
#: tell a keyless object of ours from the owner's, and says so **once** instead
#: of a finding per object (LED-4#0, r24).
OWNER_ACCOUNT_SHARED = "comment:owner-account"
OWNER_ACCOUNT_WHY = ("not checked: the harness writes with the owner's account, "
                     "so a keyless object cannot be told ours from the owner's")
#: An anchor comment belongs to `anchor.py`: its keys look like an intent key,
#: and a reconcile leaves them out (named, never counted as an orphan).
ANCHOR_KEY_PREFIX = KEY_PREFIX + "anchor-"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SETTLE_SECONDS = 120
SETTLE_MINIMUM = 30
SETTLE_GAP_SECONDS = 10
RELEASE_ATTEMPTS = 5
NOT_COMPARED = "content not compared"
#: What a row's read-back says when the answer carried no object: the state was
#: read, no object of the key was, and the row does not claim the write was sent
#: (Bitbucket's withdrawal is the absence of our approval, r17).
STATE_READ_BACK = ("the state was read: no object of this key was read (this "
                   "row does not say the write was sent)")

# The one table: per write kind of the frozen vocabulary, the `Found.kind` the
# remote reports and whether the comment listing decides (duplicates). A page, a
# status write and a prompt are comments on the tracker (plan 4.3 "Pages: a
# comment that mentions you"), so their listing decides: a transition can land
# while the search does not show it yet, and a listing that stayed empty would
# let the writer call it absent and send it twice — `status_write` reads the
# ticket's state as well, for the same reason. A custody export lands in the
# custody store and reports its own kind. A kind the table does not know cannot
# confirm.
KIND_TABLE = {
    #  kind              tracker                 code host               listing
    "comment": (("comment",), ("comment",), True),
    "plan_publish": (("plan",), ("plan",), False),
    "pr_open": (("pr", "merge"), ("pr", "merge"), False),
    "pr_merge": (("merge", "pr"), ("merge", "pr"), False),
    "prompt": (("comment",), ("comment",), True),
    "approval": (("approval",), ("approval",), False),
    "push": (("branch",), ("branch",), False),
    "status_write": (("transition",), ("check",), True),
    "field_write": (("field",), ("field",), True),
    "anchor_post": (("comment",), ("comment",), True),
    "custody_export": (("custody",), ("custody",), False),
    "page": (("comment",), ("comment",), True),
}
assert set(KIND_TABLE) == set(KINDS), "the table covers the frozen vocabulary"

#: The kinds whose object stands on the **code host**, never on the tracker: a
#: pull request, a merge, a branch and an approval. Every other kind's object is
#: the tracker's. A settle asks the adapter its kind writes to, and this is the
#: one place that says which (`gov/wiring.settle_writes`): the table above
#: cannot tell, because both adapters report the same `Found.kind` word for an
#: approval and for a comment.
CODE_HOST_KINDS = frozenset({"pr_open", "pr_merge", "push", "approval"})
assert CODE_HOST_KINDS < set(KIND_TABLE), "every kind it names is a write kind"

#: The key families whose object stands on the **code host**: the bar's own keys
#: (a pull request's approval, its withdrawal, and the findings check it posts
#: there). A write whose key starts with one is settled there whatever its kind.
CODE_HOST_KEY_PREFIXES = ("bvh:bar-approve",)

#: The key families that **spell the write kind in the key itself**. A tracker
#: answers the same `Found.kind` ("comment") for a page, a comment and a prompt,
#: so the one act that writes a row from a read (an adoption, LED-4) takes the
#: kind from here where the key carries one and from `OBJECT_KINDS` otherwise.
#: The findings list and the bar's approval share a prefix and are two writes.
#: The key family a branch push is named by; the branch is the key's own tail
#: (`bvh:push:<branch>`), so the host can find it without another placement.
PUSH_KEY = "bvh:push:"

KEY_KINDS = (
    ("bvh:bar-approve:findings:", "status_write"),
    ("bvh:bar-approve", "approval"),
    ("bvh:pr-open:", "pr_open"),
    ("bvh:merge:", "pr_merge"),
    (PUSH_KEY, "push"),
    ("bvh:page:", "page"),
    ("bvh:field:", "field_write"),
    ("bvh:publish-", "plan_publish"),
    ("bvh:s6-done:", "status_write"),
    ("bvh:anchor-", "anchor_post"),
)


def kind_for_key(key):
    """The write kind a key's own family names, or None when it names none."""
    text = str(key or "")
    for stem, kind in KEY_KINDS:
        if stem.endswith(":") or stem.endswith("-"):
            if text.startswith(stem):
                return kind
        elif (text == stem or text.startswith(stem + ":")
              or text.startswith(stem + "-")):
            return kind
    return None


#: The write kind each `Found.kind` reports, per side — the inverse of
#: `KIND_TABLE`. "comment" is the one word several write kinds share, so a key
#: family settles it (`kind_for_key`); these are what an object's own kind can.
OBJECT_KINDS = {
    "tracker": {"comment": "comment", "plan": "plan_publish",
                "transition": "status_write", "field": "field_write",
                "custody": "custody_export"},
    "code_host": {"pr": "pr_open", "merge": "pr_merge",
                  "approval": "approval", "branch": "push",
                  "check": "status_write", "comment": "comment",
                  "plan": "plan_publish", "field": "field_write",
                  "custody": "custody_export"},
}


def _check_object_kinds():
    for side, column in (("tracker", 0), ("code_host", 1)):
        for found, kind in OBJECT_KINDS[side].items():
            assert found in KIND_TABLE[kind][column], (side, found, kind)


_check_object_kinds()


def side_of(key, kind=""):
    """Which side an object stands on: `"code_host"` or `"tracker"`.

    The key's own family decides first (an approval and a pull request are on the
    host whatever kind a caller passes), then the kind, because a kind alone
    cannot tell: `status_write` is a check on a code host (the bar's findings)
    and a transition on a tracker. A row carries no adapter column (the schema is
    frozen), so the key is the record of where it was written.
    """
    text = str(key or "")
    for prefix in CODE_HOST_KEY_PREFIXES:
        if text == prefix or text.startswith(prefix + ":"):
            return "code_host"
    family = kind_for_key(text)
    if family is not None:
        return "code_host" if family in CODE_HOST_KINDS else "tracker"
    if str(kind or "") in CODE_HOST_KINDS:
        return "code_host"
    return "tracker"


def adapter_of(intent):
    """Which side an intent's object stands on (`side_of` for a stored row)."""
    return side_of(getattr(intent, "key", ""), getattr(intent, "kind", ""))


REFUSALS = set(ifc.CODES) | set(outbound_gate.CODES)

# Attempts inside call() right now: (intent id, lease id). A thread of this
# process may be in the call while another reconciles, so the own identity only
# answers "dead" when no thread of it is inside the call for this attempt.
_CALLS = set()
_CALLS_LOCK = threading.Lock()
# Leases this process could not release; the next writer of the process tries.
_LEFTOVERS = []
_LEFTOVERS_LOCK = threading.Lock()


@contextlib.contextmanager
def _in_call(intent, lease):
    key = (intent.intent_id, getattr(lease, "lease_id", None))
    with _CALLS_LOCK:
        _CALLS.add(key)
    try:
        yield
    finally:
        with _CALLS_LOCK:
            _CALLS.discard(key)


def _remember_leftover(lease_id, owner_id):
    with _LEFTOVERS_LOCK:
        _LEFTOVERS.append((lease_id, owner_id))


def _take_leftovers():
    """The left-overs of this process that no live attempt is using now."""
    with _LEFTOVERS_LOCK:
        with _CALLS_LOCK:
            busy = {lease_id for _intent, lease_id in _CALLS}
        take = [one for one in _LEFTOVERS if one[0] not in busy]
        _LEFTOVERS[:] = [one for one in _LEFTOVERS if one[0] in busy]
    return take


def _expected(kind, adapter):
    """(the Found kinds this write may report, whether the listing decides)."""
    tracker, host, uses_listing = KIND_TABLE[kind]
    if isinstance(adapter, outbound_gate.GatedTrackerAdapter):
        return tracker, uses_listing
    return host, uses_listing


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
    expected_version: Optional[str] = None
    intended_value: Optional[str] = None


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


class Reading(NamedTuple):
    """What one reading of the tracker says about an intent's key.

    `found` is the object; `absent` is a sure absence (the lookup said so and,
    where the kind has a listing, the listing did not show the key); anything
    else is doubt with its reason, and doubt never confirms and never sends.
    `compared` says whether the object's content hash was read and matched.
    """
    verdict: str
    found: object
    compared: bool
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


def _same_ticket(one, two):
    """Two spellings of one ticket key: case and outer spaces do not differ."""
    return str(one).strip().casefold() == str(two).strip().casefold()


def _comments(value):
    """A listing: a list whose every entry is a comment — anything else is None.

    One check for the four readers of a listing (r8, point 3): a list with an
    entry that is no comment, a dict, a tuple, a string or `None` is not read.
    """
    if not isinstance(value, list):
        return None
    if any(not isinstance(one, ifc.Comment) for one in value):
        return None
    return value


def _own_note(intent):
    """The text the writer posts for an intent whose object was found without it."""
    return "the %s for %s" % (str(intent.kind).replace("_", " "), intent.key)


def body_with_key(body, key, placement="comment:last-line"):
    body = body or ""
    if placement == "commit:trailer":
        return body.rstrip("\n") + "\n\nBvh-Intent: " + key
    return body.rstrip("\n") + ("\n" if body.strip() else "") + key


def _answer_of(answered):
    """The platform's own answer to a write, from what the call returned.

    A call that returns a delivery with a `read_back` answered; one that raised,
    or returned nothing, did not. The host builds the words from the reply it
    read (r22); nothing is copied from the intent.
    """
    text = getattr(answered, "read_back", None)
    if not isinstance(text, str):
        return None
    return text.strip() or None


#: The kinds whose object is a comment on a ticket: their intent's `target` is
#: that ticket's key (r25 1). `ticket_key` is the *subject* the record names and
#: may be another ticket (a page about PROJ-7 is written on the page ticket), so
#: it is never the ticket to read the object from. The code-host kinds and
#: `custody_export` keep the frozen `lookup_by_key`: their target is a number, a
#: branch or a store, not a ticket.
TICKET_TARGET_KINDS = ("comment", "plan_publish", "field_write", "status_write",
                       "page", "prompt", "anchor_post")


def _word(adapter, state):
    """The platform's word for a harness state, through the adapter's own map.

    r25 (2): `read_ticket` answers the platform's word ("Done"); a comparison
    with a harness state ("DONE") asks the adapter's one translator, which the
    gate forwards. An adapter without it (a scene, a double) answers the state as
    it came.
    """
    reader = getattr(adapter, "platform_word", None)
    if callable(reader):
        try:
            return str(reader(state))
        except Exception:                  # noqa: BLE001 - the word as it came
            return str(state)
    return str(state)


def _lookup(adapter, intent, key=None):
    """The key's object: the ticket it was **written on** first, the search after.

    r25 (1): the ticket is the intent's `target` -- the object's own ticket -- and
    only for a kind whose object is a comment on a ticket (`TICKET_TARGET_KINDS`)
    and whose object stands on the tracker (`adapter_of`). `ticket_key` is the
    subject and may be another ticket or none; asking it answered "missing" for a
    page written on the page ticket, and the page was written again. An adapter
    without `lookup_on`, or any other kind, keeps the frozen `lookup_by_key`.
    """
    wanted = key or getattr(intent, "key", None)
    reader = getattr(adapter, "lookup_on", None)
    ticket = str(getattr(intent, "target", "") or "").strip()
    if (ticket and callable(reader)
            and getattr(intent, "kind", None) in TICKET_TARGET_KINDS
            and adapter_of(intent) == "tracker"):
        return reader(ticket, wanted)
    return adapter.lookup_by_key(wanted)


def _answer_required(adapter, intent):
    """Does this write need the platform's own answer before it may confirm?

    The host says so, for the intent at hand (`answer_required`): Bitbucket's
    **withdrawal** is an absence, and an absence read without the DELETE's answer
    proves nothing -- a replica that never saw the approval looks the same as a
    DELETE that landed (r22). An approval is a positive fact at its head, so it
    needs no answer; GitHub declares nothing and is not touched.
    """
    ask = getattr(adapter, "answer_required", None)
    if not callable(ask):
        return False
    try:
        return bool(ask(intent))
    except Exception:                              # noqa: BLE001 - no claim made
        return False


def _field_name(intent):
    """The field a field write wrote: `key_placement` is `field:<name>` for it."""
    placement = str(getattr(intent, "key_placement", "") or "")
    if not placement.startswith("field:"):
        return None
    return placement[len("field:"):] or None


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
                 owner_account="", settle_seconds=SETTLE_SECONDS, scanner=None,
                 clock=None, sleep=None, processes=None, lease_store=None,
                 gate=None, owner_id=None, created_by=None, scan_timeout=10.0):
        self.path = Path(path)
        self.lane = _text(lane, "start", "lane")
        self.repo = _text(repo, "start", "repo")
        self.bot_account = bot_account
        #: The account the project config names as the tracker's owner
        #: (`tracker.owner`), as the tick passes it: under one login the drift's
        #: own account is this one, and a keyless object cannot be attributed.
        self.owner_account = str(owner_account or "").strip()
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
        #: The lease this call holds right now, and the owner it writes as (one
        #: act, one lease: `holding` nests, r20 (8)).
        self._held_lease = None
        self._held_owner = None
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
        # a lease store the writer made is the writer's to close: one it was
        # given belongs to the caller (a close that opens one per call would
        # otherwise keep the store's file open on Windows)
        self._own_leases = lease_store is None
        self._leases = lease_store or leases_module.LeaseStore(self.path)
        self._processes = tuple((ifc.ProcessIdentity.current(),)
                                if processes is None else processes)
        if not self._processes:
            raise RemoteWriteRefused("start", ifc.ARGUMENT_MISSING,
                                     "a write takes the lease with its own "
                                     "process in the list")
        # the state a status write meant to set, so its settle can read it back
        self._intended_state = None

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if getattr(self, "_own_leases", False) and self._leases is not None:
            try:
                self._leases.close()
            except Exception:                  # noqa: BLE001 - closing anyway
                pass
            self._leases = None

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
                      created_at=row["created_at"],
                      expected_version=row["expected_version"],
                      intended_value=row["intended_value"])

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
        """Release what this process left behind, unless an attempt uses it."""
        for lease_id, owner_id in _take_leftovers():
            if not self._release_until(lease_id, owner_id,
                                       "left over from an earlier call"):
                _remember_leftover(lease_id, owner_id)

    def _release_until(self, lease_id, owner_id, reason):
        for _attempt in range(RELEASE_ATTEMPTS):
            try:
                self._leases.release(lease_id, owner_id, reason)
                return True
            except ifc.InterfaceRefused as exc:
                if _locked(exc) or exc.code == ifc.LOCK_HELD:
                    self._sleep(0.2)
                    continue
            except Exception:
                pass
            return False
        return False

    @contextlib.contextmanager
    def holding(self, ttl_seconds=60):
        """Take this call's own lease, or refuse; release it afterwards.

        A lease of the same repo held by anybody else is `lease_held` while its
        owner can be shown *alive* (a process of it, or a descendant, reads
        alive or unreadable) — and is reclaimed when every one of them reads
        dead, whether or not its end time has passed: a governor killed inside a
        write leaves a minute of its lease behind, and the restart's one lookup
        must not wait it out (LED-4 R24). The store makes the death test; this
        call only names the refusal.

        One act, one lease (r20 (8)): a caller that already holds this writer's
        lease -- the bar's approve/withdraw/list, whose check, look-up and write
        are one act -- nests, and takes no second lease (the store would answer
        another owner's).
        """
        if getattr(self, "_held_lease", None) is not None:
            yield self._held_lease
            return
        self._release_own_leftovers()
        owner = self._owner()
        now = self._now()
        for lease in self._leases.held(scope=self.repo):
            if lease.kind != "remote_write" or lease.owner_id == owner:
                continue
            # past its end the ordinary rule applies — the expiry is the
            # evidence, and a lease without a process row is reclaimed by it (a
            # restored store's row-less lease would otherwise hold the repo for
            # ever: no shipped command calls release_overdue); before its end
            # the dead-owner rule applies, and a row-less lease is UNREADABLE
            # and held. A living owner is refused by both.
            past = str(lease.ends_at) <= now
            try:
                self._leases.reclaim(lease.lease_id, (), dead_owner=not past)
            except ifc.InterfaceRefused as exc:
                # r30: the store's own words travel with the refusal -- which
                # pid, its creation time, whether the end had passed -- so the
                # reading of a stuck row names its cause instead of "a lease".
                raise RemoteWriteRefused(
                    "lease", ifc.LEASE_HELD,
                    f"{self.repo} is held by {lease.owner_id!r} until "
                    f"{lease.ends_at} ({exc.code}: {exc.detail})") from None
        try:
            lease = self._leases.acquire_remote_write(
                self.repo, owner, self._processes, ttl_seconds)
        except ifc.InterfaceRefused as exc:
            code = exc.code if exc.code in (ifc.LEASE_HELD, ifc.LEASE_INVALID,
                                            ifc.LOCK_HELD) else ifc.LEASE_HELD
            raise RemoteWriteRefused("lease", code,
                                     f"the repo's lease was not taken "
                                     f"({exc.code})") from None
        self._held_lease = lease
        try:
            yield lease
        finally:
            self._held_lease = None
            if not self._release_until(lease.lease_id, owner,
                                       "the write path is done"):
                _remember_leftover(lease.lease_id, owner)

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
              run_id=None, key_placement="comment:last-line", created_by=None,
              expected_version=None, intended=None, state_before=None,
              store_intended=True):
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
        # A field write's body is the value alone: the key lives in a note
        # comment the tracker posts after the field, and the object the lookup
        # answers carries the hash of the field's current value — never of the
        # value with the key line on it. An approval's body is the fact it
        # states (bar/approval.fact: the PR, the head, the state): the key lives
        # in the intent row and, on GitHub, in the object's own text, and the
        # object the lookup answers carries the hash of that fact alone — a key
        # no platform shows (Bitbucket's) would otherwise be unhashable by the
        # host, and a confirm would never compare.
        hashed = (body_hash(body) if kind in ("field_write", "approval")
                  else body_hash(body_with_key(body, key, key_placement)))
        # What the write stands on, stored with it (review2 W1): the version it
        # was read at, and the state (a status write) or value digest (a field
        # write) it means to set. A resend reads these from the row; nobody
        # re-reads the version for a retry.
        stand_version = (None if expected_version is None
                         else _text(expected_version, "begin",
                                    "expected_version", allow_empty=True))
        if stand_version is None and state_before is not None:
            # a status write stands on the state it read before the send: the
            # column holds it, so a resend (a restarted process included) decides
            # exactly as the first send did (review2 W4)
            stand_version = _text(state_before, "begin", "state_before",
                                  allow_empty=True)
        # a status write's state rule is the **tracker's**: on a code host the
        # same kind is a check (the bar's findings), whose body is text, not a
        # state, and its settle must not read a ticket back
        tracker_status = (kind == "status_write" and isinstance(
            adapter, outbound_gate.GatedTrackerAdapter))
        stand_value = (intended if intended is not None
                       else (body_hash(body) if kind == "field_write"
                             else (body if tracker_status else None)))
        if not store_intended:
            # D1: a caller whose call checks the platform's own history declares
            # it, and the intent stores no intended state — no state rule applies
            stand_value = None
        candidate = Intent(
            intent_id=intent_id, key=key, kind=kind, state="INTENDED",
            target=target, key_placement=key_placement, ticket_key=ticket_key,
            run_id=run_id, body_hash=hashed, body_ref=None,
            created_by=_text(created_by or self.created_by, "begin",
                             "created_by"), created_at=self._now(),
            expected_version=stand_version, intended_value=stand_value)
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
                    # r29: a settled intent answers from its row whatever the
                    # ticket reads now. r31: except a settled end that is NOT a
                    # landing (another account's move): the row stands on the
                    # state it meant to write from, the platform has moved, and a
                    # repeat of it is refused by its own version
                    if (result is not None and result.outcome == "REFUSED"
                            and expected_version is not None
                            and held.expected_version != stand_version):
                        raise RemoteWriteRefused(
                            "begin", ifc.DUPLICATE_EVENT,
                            f"the key {key} stands on version "
                            f"{held.expected_version!r}, settled without landing, "
                            f"and this call hands in {stand_version!r}: a write "
                            f"is not re-based by reading again, and nothing is "
                            f"sent")
                    return held, "confirmed", result
                if (expected_version is not None
                        and held.expected_version != stand_version
                        and stand_version != _word(adapter,
                                                   held.intended_value or "")):
                    # r29: a state that is neither the one it stood on nor the
                    # one it meant is a re-base -- somebody else moved the
                    # ticket, and the act is not sent into their column.
                    # r31: the note a landed move of ours still owes is posted
                    # here (the move happened; only its record was lost), then
                    # the refusal stands
                    if held.kind == "status_write":
                        try:
                            since = getattr(adapter, "moved_since", None)
                            if callable(since) and since(
                                    held.target, held.intended_value or "",
                                    held.expected_version, held.created_at):
                                self._ensure_note(adapter, held)
                        except Exception:      # noqa: BLE001 - the refusal stands
                            pass
                    raise RemoteWriteRefused(
                        "begin", ifc.DUPLICATE_EVENT,
                        f"the key {key} stands on version "
                        f"{held.expected_version!r}, and this call hands in "
                        f"{stand_version!r}: a write is not re-based by "
                        f"reading again, and nothing is sent")
                if held.state == "INTENDED" and result is None:
                    if self._listing(adapter, held, poll=True):
                        # the key is on the ticket and the row was never claimed:
                        # the write landed, and nothing is sent again (W5)
                        return held, "landed", result
                    return held, "retry", None
                if (held.state in OPEN_STATES and result is not None
                        and result.outcome == "NOT_FOUND"):
                    return held, "retry", result
                return held, "doubt", result
            try:
                conn.execute(
                    "INSERT INTO remote_write_intents(intent_id, key, kind, "
                    "state, target, key_placement, ticket_key, run_id, "
                    "body_hash, body_ref, created_by, created_at, "
                    "expected_version, intended_value) "
                    "VALUES(?, ?, ?, 'INTENDED', ?, ?, ?, ?, ?, NULL, ?, ?, ?, "
                    "?)",
                    (candidate.intent_id, candidate.key, candidate.kind,
                     candidate.target, candidate.key_placement,
                     candidate.ticket_key, candidate.run_id,
                     candidate.body_hash, candidate.created_by,
                     candidate.created_at, candidate.expected_version,
                     candidate.intended_value))
            except sqlite3.IntegrityError as exc:
                raise RemoteWriteRefused(
                    "begin", ifc.REQUEST_INVALID,
                    f"the key {key} could not be claimed: {exc}") from None
            return candidate, "new", None

    def claim(self, intent, lease):
        """One attempt, marked before the call; no return mark yet."""
        lease_id = str(getattr(lease, "lease_id", "") or "")
        with self._writing("claim") as conn:
            live = conn.execute("SELECT state, ends_at FROM leases WHERE id=?",
                                (lease_id,)).fetchone() if lease_id else None
            if live is None or live["state"] != "held" \
                    or str(live["ends_at"]) <= self._now():
                raise RemoteWriteRefused(
                    "claim", ifc.LEASE_NOT_HELD,
                    "this call's lease is not live; nothing is marked")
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
                try:
                    conn.execute(
                        "INSERT INTO remote_write_results(intent_id, outcome, "
                        "remote_id, read_back, body_hash, written_at, "
                        "confirmed_at, reconcile_seq) VALUES(?, "
                        "'OUTCOME_UNKNOWN', NULL, NULL, ?, NULL, NULL, ?)",
                        (intent.intent_id, intent.body_hash, attempt))
                except sqlite3.IntegrityError:
                    raise RemoteWriteRefused(
                        "claim", ifc.ILLEGAL_TRANSITION,
                        "another taker wrote the result row") from None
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
                try:
                    conn.execute(
                        "INSERT INTO remote_write_results(intent_id, outcome, "
                        "remote_id, read_back, body_hash, written_at, "
                        "confirmed_at, reconcile_seq) VALUES(?, ?, ?, ?, ?, ?, "
                        "NULL, 1)",
                        (intent.intent_id, outcome, remote_id, read_back,
                         intent.body_hash, self._now()))
                except sqlite3.IntegrityError:
                    conn.execute(
                        "UPDATE remote_write_results SET outcome=?, "
                        "remote_id=?, read_back=?, written_at=? WHERE "
                        "intent_id=?", (outcome, remote_id, read_back,
                                        self._now(), intent.intent_id))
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
        """A doubt outcome, recorded when the store takes it; never raises."""
        try:
            if result is None:
                result = self.result(intent.intent_id)
            with self._writing("doubt") as conn:
                conn.execute("UPDATE remote_write_intents SET state=? WHERE "
                             "intent_id=? AND state IN ('INTENDED', 'WRITTEN', "
                             "'OUTCOME_UNKNOWN')", (state, intent.intent_id))
        except Exception as exc:
            why = (f"{why} (the store did not take the doubt row: "
                   f"{type(exc).__name__})")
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

    def _ticket_state(self, adapter, intent):
        """The state the intent's ticket reads back, or None when unreadable.

        One read, never a guess: a ticket that cannot be read is doubt about the
        transition, and an adapter that is not the tracker (a code host, whose
        status write is a check) has no ticket to read.
        """
        reader = getattr(adapter, "read_ticket", None)
        if not callable(reader):
            return None
        try:
            return getattr(reader(intent.target), "state", None)
        except Exception:
            return None

    LOOKUP_WINDOW = 2.0

    def _listing(self, adapter, intent, poll=False):
        """The objects that carry this intent's key, polled within the window.

        A listing can lag a write as its search can (review2 S4), so `look_at`
        polls both inside **one** bounded window — the writer's `LOOKUP_WINDOW`,
        never its settle window (that one is for a lost write, not for a read).
        """
        if not poll:
            return self._listing_once(adapter, intent)
        # the window is measured on the writer's own clock (a test injects a
        # fake one), in a few bounded polls: a listing that lags a moment is
        # read again, a listing that is absent stays absent
        deadline = self._clock() + self.LOOKUP_WINDOW
        gap = min(0.1, self.LOOKUP_WINDOW / 4)
        answer = self._listing_once(adapter, intent)
        for _attempt in range(20):
            if answer or self._clock() >= deadline:
                break
            self._sleep(gap)
            answer = self._listing_once(adapter, intent)
        return answer

    def _listing_once(self, adapter, intent):
        _kinds, uses_listing = _expected(intent.kind, adapter)
        if not uses_listing:
            return []
        reader = getattr(adapter, "read_comments", None)
        if not callable(reader):
            # a code host's status write is a check, not a comment: there is no
            # listing to read, and its lookup is the whole evidence. A tracker
            # that cannot list is a fault, and reads as doubt.
            if isinstance(adapter, outbound_gate.GatedCodeHost):
                return []
            return None
        try:
            comments = reader(intent.target)
        except Exception:
            return None
        comments = _comments(comments)
        if comments is None:
            return None
        return [comment for comment in comments
                if getattr(comment, "key", None) == intent.key]

    def look_at(self, adapter, intent, demand_target=False, state=None):
        """What the tracker says about this intent's key: one reading, one rule.

        `settle` (after a write) and `send` (before one, in a restored store) ask
        the same question and must get the same answer, so the checks live here
        once: the listing where the kind has one — read on **this** intent's
        target, exactly one object, carrying this key — then the lookup, the key
        it answers, the kind it reports, and a content hash that was read and
        matches. Anything short of that is doubt, with its reason; only a lookup
        that answers missing (and a listing that does not show the key) is an
        absence.

        `state` is the state a `status_write` meant to set. A transition can land
        while neither the lookup nor the listing shows it yet, and "absent" there
        would send it a second time: a ticket that already reads back in that
        state is doubt, never absence, and one that reads another state is doubt
        too (the transition did not land). Without `state` the reading is the one
        it always was.

        `demand_target` is the one rule a restored store's `send` adds: a listing
        that does not show the key while the lookup finds it somewhere is an
        object on another ticket, and a send for this target settles nothing
        (`settle` keeps the behaviour it always had there).
        """
        expected, uses_listing = _expected(intent.kind, adapter)
        listing = self._listing(adapter, intent,
                                poll=(state is not None
                                      or intent.kind in ("field_write",)))
        if listing is not None:
            # r28: the writer's own note for this write is not the object; a
            # settle that posted it and died before its row does not read it
            listing = [row for row in listing
                       if _own_note(intent) not in (getattr(row, "body", "") or "")]
        if uses_listing and listing is None:
            return Reading("doubt", None, False, "the listing failed")
        if listing is not None and len(listing) > 1:
            return Reading("doubt", None, False,
                           f"{len(listing)} objects carry {intent.key}: "
                           f"duplicate, so delete all but one on the tracker, "
                           f"then reconcile")
        reads = self._ticket_state(adapter, intent) if state is not None else None
        try:
            found = _lookup(adapter, intent)
            if getattr(found, "body_hash", None) == body_hash(
                    body_with_key(_own_note(intent), intent.key)):
                # r28: the writer's own note for this write is not the object it
                # is looking for -- a settle that posted it and died before its
                # row does not read it as the write
                raise ifc.InterfaceRefused(INTERFACE, "lookup_by_key",
                                           ifc.KEY_LOOKUP_MISSING, intent.key)
        except ifc.InterfaceRefused as exc:
            if exc.code == ifc.KEY_LOOKUP_MISSING:
                if listing:
                    return Reading("doubt", None, False,
                                   "the listing shows it, the lookup does not "
                                   "yet")
                if state is not None and reads == _word(adapter, state):
                    mover = getattr(adapter, "moved_by_us", None)
                    if not callable(mover):
                        return Reading("doubt", None, False,
                                       f"the ticket already reads {state!r} and "
                                       f"this adapter cannot say whose move it "
                                       f"was: in doubt, nothing is sent")
                    try:
                        ours = bool(mover(intent.target, state,
                                          intent.expected_version,
                                          intent.created_at))
                    except Exception:      # noqa: BLE001 - unreadable = doubt
                        return Reading("doubt", None, False,
                                       f"the ticket already reads {state!r} and "
                                       f"its change history could not be read: "
                                       f"in doubt, nothing is sent")
                    if ours:
                        # r27 (3): the ticket reads the state this write meant,
                        # and the platform's own history shows THIS move: the
                        # newest status change, by our account, from the state it
                        # stood on to the one meant, not older than the attempt.
                        return Reading("landed", None, False,
                                       f"the ticket reads {state!r} and this "
                                       f"harness moved it there: the write "
                                       f"landed")
                    # r31 (audit-jc9 1, 2): another account moved it there and
                    # our object is not on the ticket -- the write did NOT land.
                    # Before the window it is doubt; after it the intent ends as
                    # settled, not ours, and the owner hears it once.
                    age = self._clock() - _epoch(intent.created_at)
                    if age < self.settle_seconds:
                        return Reading(
                            "doubt", None, False,
                            f"another account moved the ticket to {state!r}, the "
                            f"state this write meant, and our object is not "
                            f"there: the write cannot be confirmed or repeated "
                            f"yet (the settle window has not passed)")
                    return Reading(
                        "elsewhere", None, False,
                        f"another account moved the ticket to {state!r}, the "
                        f"state this write meant: nothing of ours was written")
                if state is not None and reads != _word(
                        adapter, intent.expected_version):
                    # neither the state it stood on nor the one it meant. r28:
                    # the history decides -- OUR move to the state since the
                    # attempt means it landed and a person moved the ticket on
                    # (the note is owed, the move is not made again); no such
                    # move means it never landed, and the window decides the
                    # rest. An adapter that cannot answer keeps the old doubt.
                    since = getattr(adapter, "moved_since", None)
                    if callable(since):
                        try:
                            moved = bool(since(intent.target, state,
                                               intent.expected_version,
                                               intent.created_at))
                        except Exception:      # noqa: BLE001 - unreadable = doubt
                            return Reading(
                                "doubt", None, False,
                                f"the ticket reads {reads!r} and its change "
                                f"history could not be read: in doubt, nothing "
                                f"is sent")
                        if moved:
                            return Reading(
                                "moved_on", None, False,
                                f"the move to {state!r} landed and the ticket "
                                f"reads {reads!r} since: moved on, nothing is "
                                f"sent again")
                        return Reading("absent", None, False,
                                       f"not found, and the history shows no "
                                       f"move of ours to {state!r} since the "
                                       f"attempt (the ticket reads {reads!r})")
                    return Reading("doubt", None, False,
                                   f"the ticket reads {reads!r}, neither the "
                                   f"state before ({intent.expected_version!r}) "
                                   f"nor the intended one ({state!r}): in doubt, "
                                   f"never absent, nothing is sent again")
                if state is not None:
                    # r28: the ticket reads the state it stood on -- the move may
                    # still have landed and a person moved it back, its note
                    # never written. The history answers that (our move since the
                    # attempt, not necessarily the newest change): landed and
                    # moved on, nothing is sent again. Otherwise the window
                    # holds: a request of ours under way may write a moment later.
                    since = getattr(adapter, "moved_since", None)
                    if callable(since):
                        try:
                            moved_on = bool(since(intent.target, state,
                                                  intent.expected_version,
                                                  intent.created_at))
                        except Exception:      # noqa: BLE001 - unreadable = doubt
                            return Reading(
                                "doubt", None, False,
                                f"the ticket reads {reads!r} and its change "
                                f"history could not be read: in doubt, nothing "
                                f"is sent")
                        if moved_on:
                            return Reading(
                                "moved_on", None, False,
                                f"the move to {state!r} landed and the ticket was "
                                f"moved back to {reads!r} since: moved on, "
                                f"nothing is sent again")
                    return Reading("absent", None, False,
                                   f"not found, and the ticket still reads "
                                   f"{reads!r}, the state it stood on")
                return Reading("absent", None, False, "not found")
            return Reading("doubt", None, False,
                           f"the lookup answered {exc.code}: "
                           f"{(exc.detail or '')[:200]}")
        except Exception as exc:
            return Reading("doubt", None, False,
                           f"the lookup failed ({type(exc).__name__})")
        if getattr(found, "key", None) != intent.key:
            return Reading("doubt", None, False,
                           "the lookup answered another key")
        if getattr(found, "kind", None) not in expected:
            return Reading("doubt", None, False,
                           f"the remote kind is {getattr(found, 'kind', None)!r}, "
                           f"not one of {list(expected)!r}")
        if demand_target and uses_listing and not listing:
            return Reading("doubt", None, False,
                           f"the object stands on another ticket: the listing of "
                           f"{intent.target} does not show it")
        digest = getattr(found, "body_hash", None)
        if digest and digest != intent.body_hash:
            return Reading("doubt", None, False, "the content differs")
        if not digest:
            return Reading("found", found, False,
                           "the content hash was not read")
        return Reading("found", found, True, "")

    def _attempted(self, stored):
        """Did this store's own send path mark an attempt for this intent?

        `claim` writes the marks **before** the remote call: the result row (an
        outcome, no return mark yet) and `body_ref=lease:<id>`. The return mark
        (`written_at`) is written after the call and is no part of the evidence —
        a process killed inside the call, or one whose honest write had no hash
        to compare, still attempted the write (r8, a1). Nothing else in the
        frozen schema says "this store tried".
        """
        if not str(stored.body_ref or "").startswith("lease:"):
            return False
        return self.result(stored.intent_id) is not None

    def _holds_restore(self, call):
        """Does this store hold a restore at all, accepted or not?

        In such a store a lookup by key cannot say which ticket an object stands
        on, so `settle` demands the target even when the attempt is proven
        (r8, b1/b2).
        """
        import resume
        try:
            marker = resume.restore_state(self._conn)
        except Exception as exc:
            raise RemoteWriteRefused(
                call, getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                f"the restore marker cannot be read: {type(exc).__name__}: {exc}"
            ) from None
        return marker.get("state") not in (None, "none")

    def settle(self, adapter, intent, lease, state=None):
        """One intent, one lookup: LANDED/CONFIRMED, NOT_FOUND, or doubt.

        Two questions, not one (r8 a3): the **target** is demanded unless this
        store's own send path marked the attempt and the store holds no restore
        (a lookup by key cannot say which ticket an object stands on after a
        restore); the **content hash** is demanded only when no attempt is
        marked, because without one nothing tells this write from another.
        `state` is the state a `status_write` meant to set, so a transition that
        landed while the search does not show it yet is doubt, never absence.
        """
        self._require_gated(adapter, "settle")
        stored = self.intent(intent.intent_id)
        if stored is None:
            raise RemoteWriteRefused("settle", ifc.ARGUMENT_MISSING,
                                     "the intent row is gone")
        if stored.state == "CONFIRMED":
            return WriteOutcome(stored, self.result(stored.intent_id), False,
                                "already confirmed")
        current = self.result(stored.intent_id)
        if stored.kind == "field_write":
            settled = self._field_settle(adapter, stored, current)
            if settled is not None:
                return settled
        if _answer_required(adapter, stored) and not str(
                getattr(current, "read_back", "") or "").strip():
            return self._unanswered(stored, lease, current)
        attempted = self._attempted(stored)
        # the state the write meant to set comes from the row, so a reconcile
        # decides exactly as the send did (review2 W4)
        intended = (stored.intended_value
                    if stored.kind == "status_write" else state)
        reading = self.look_at(
            adapter, stored,
            demand_target=not attempted or self._holds_restore("settle"),
            state=intended)
        if stored.kind == "field_write" and reading.verdict == "doubt" \
                and reading.why == "the content differs":
            # The field holds another value. If the note comment is there, ours
            # landed and somebody else has overwritten it since: a settled end,
            # never sent again. Without the note it is someone else's write, and
            # the settle window decides NOT_FOUND — the next send then runs into
            # the expected version, so nobody's value is destroyed either way.
            if self._listing(adapter, stored):
                return self._overwritten(stored, current)
            _kinds, uses_listing = _expected(stored.kind, adapter)
            return self._not_found(adapter, stored, lease, current,
                                   uses_listing)
        if reading.verdict == "moved_on":
            # r28: the move happened (the history says so), the ticket was moved
            # back, and only our note is missing -- the record is owed and the
            # transition is not made again.
            if not self._ensure_note(adapter, stored):
                return self._doubt(stored, f"{reading.why}: the note could not be "
                                           f"posted, so it is owed, never "
                                           f"confirmed", current)
            return self._land(stored, None, current, reading.why)
        if reading.verdict == "elsewhere":
            # r31: another account's move, our write never landed -- the intent
            # ends as settled and NOT ours; no note is posted (we have none to
            # post) and nothing is sent again. The owner hears it once (the
            # tick's page reads the reason's words).
            return self._settled_end(
                stored, current, "not ours: " + reading.why,
                f"{reading.why}: the intent ends, nothing is sent again")
        if reading.verdict == "doubt":
            return self._doubt(stored, f"{reading.why}: in doubt, never "
                                       f"confirmed", current)
        if reading.verdict == "landed":
            # r26: the state is the proof (the platform's history names this
            # harness as the mover); there is no object, so the row claims none.
            # r28: and the note it owes is posted here or the land waits.
            if not self._ensure_note(adapter, stored):
                return self._doubt(stored, f"{reading.why}: the note could not be "
                                           f"posted, so it is owed, never "
                                           f"confirmed", current)
            return self._land(stored, None, current, reading.why)
        if reading.verdict == "absent":
            _kinds, uses_listing = _expected(stored.kind, adapter)
            # r27: the settle window covers a request STILL UNDER WAY (the client
            # gave up at its timeout, the platform writes a moment later), not
            # only a lagging search -- so an absence is final after
            # `settle_seconds` whatever read it, in a sweep too.
            return self._not_found(adapter, stored, lease, current, uses_listing)
        self._ensure_note(adapter, stored)
        if not attempted and not reading.compared:
            return self._doubt(
                stored, "the object is there but its content hash was not read, "
                        "and only a hash tells this write from another: in "
                        "doubt, never confirmed", current)
        return self._land(stored, reading.found, current,
                          None if reading.compared else NOT_COMPARED)

    def _unanswered(self, stored, lease, current):
        """The platform never answered this write: doubt, then written again.

        The look-up may well find the object (a Bitbucket withdrawal's absence is
        the same whether the DELETE landed or a replica never saw the approval),
        so the absence is not read as the answer: inside the settle window the row
        is doubt, and past it the row ends `NOT_FOUND` -- "may be written again",
        which the next sweep's send does (a repeated DELETE at one head is safe).
        """
        why = ("the platform's own answer to this write was never read: "
               "nothing is confirmed")
        if current is None or current.written_at is None:
            try:
                self._returned(stored)
            except Exception:                      # noqa: BLE001 - the doubt stands
                pass
            return self._doubt(stored, why, self.result(stored.intent_id))
        age = self._clock() - _epoch(current.written_at)
        if age < self.settle_seconds:
            return self._doubt(stored, f"{why} ({age:.0f}s, under "
                                       f"{self.settle_seconds:g}s)", current)
        self._require_lease("settle")
        with self._writing("not_found") as conn:
            conn.execute("UPDATE remote_write_intents SET state='WRITTEN' "
                         "WHERE intent_id=?", (stored.intent_id,))
            present = conn.execute(
                "SELECT 1 FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone()
            if present is None:
                conn.execute(
                    "INSERT INTO remote_write_results(intent_id, outcome, "
                    "remote_id, read_back, body_hash, written_at, confirmed_at, "
                    "reconcile_seq) VALUES(?, 'NOT_FOUND', NULL, ?, ?, ?, NULL, "
                    "1)",
                    (stored.intent_id, stored.read_back, self._now()))
            else:
                conn.execute("UPDATE remote_write_results SET "
                             "outcome='NOT_FOUND' WHERE intent_id=?",
                             (stored.intent_id,))
            again = self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone())
        return WriteOutcome(stored._replace(state="WRITTEN"), again, False,
                            f"{why}: the write is done again")

    def _land(self, stored, found, current, note):
        """LANDED then CONFIRMED, in one transaction; a row is created when
        the attempt never wrote one, and no CONFIRMED exists without it.

        An answer with no remote object is an answer from the **state** (a
        withdrawal on a host that shows no object for one, r17): the row claims
        no object, and its read-back says in words what was read -- the state,
        no object, and nothing about whether the write was sent.
        """
        # r23 (3): the act's own lease, lapsed before the landing, is not used to
        # write a CONFIRMED row -- the doubt stands and the next sweep looks
        # again. A settle outside any act (a close that holds none) is untouched.
        if getattr(self, "_held_owner", None):
            self._require_lease("settle")
        remote = getattr(found, "remote_id", None) or None
        # the answer the platform gave the write stands in the row already (r22);
        # the absence's words are for a row that carries no answer
        answer = str(getattr(current, "read_back", "") or "").strip()
        read_back = answer or note or getattr(found, "body_hash", None)
        if remote is None and not answer:
            read_back = STATE_READ_BACK
        with self._writing("settle") as conn:
            row = conn.execute("SELECT state FROM remote_write_intents WHERE "
                               "intent_id=?", (stored.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("settle", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            if row["state"] == "CONFIRMED":
                return WriteOutcome(stored._replace(state="CONFIRMED"),
                                    self.result(stored.intent_id), False,
                                    "already confirmed")
            present = conn.execute(
                "SELECT 1 FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone()
            if present is None:
                try:
                    conn.execute(
                        "INSERT INTO remote_write_results(intent_id, outcome, "
                        "remote_id, read_back, body_hash, written_at, "
                        "confirmed_at, reconcile_seq) VALUES(?, 'LANDED', ?, ?, "
                        "?, ?, ?, 0)",
                        (stored.intent_id, remote, read_back,
                         stored.body_hash, self._now(), self._now()))
                except sqlite3.IntegrityError:
                    raise RemoteWriteRefused(
                        "settle", ifc.ILLEGAL_TRANSITION,
                        "another taker wrote the result row") from None
            else:
                changed = conn.execute(
                    "UPDATE remote_write_results SET outcome='LANDED', "
                    "remote_id=?, read_back=?, body_hash=?, "
                    "written_at=COALESCE(written_at, ?), confirmed_at=? WHERE "
                    "intent_id=?",
                    (remote, read_back,
                     stored.body_hash, self._now(), self._now(),
                     stored.intent_id))
                if changed.rowcount != 1:
                    raise RemoteWriteRefused("settle", ifc.ILLEGAL_TRANSITION,
                                             "the result row moved under the "
                                             "confirmation")
            cursor = conn.execute(
                "UPDATE remote_write_intents SET state='CONFIRMED' WHERE "
                "intent_id=? AND state IN ('INTENDED', 'WRITTEN', "
                "'OUTCOME_UNKNOWN')", (stored.intent_id,))
            if cursor.rowcount != 1:
                raise RemoteWriteRefused("settle", ifc.ILLEGAL_TRANSITION,
                                         "the intent moved under the "
                                         "confirmation")
            landed = self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone())
            if landed is None or landed.outcome != "LANDED":
                raise RemoteWriteRefused("settle", ifc.SCHEMA_REFUSED,
                                         "no LANDED row to confirm")
        return WriteOutcome(stored._replace(state="CONFIRMED"), landed, False,
                            "landed and confirmed" + (f" ({note})" if note else ""))

    def _lease_process_lives(self, intent):
        """A *foreign* process recorded for the attempt's lease keeps it in doubt.

        The classification is the lease store's own (`liveness`: alive / dead /
        unreadable, with unreadable holding), never a second rule: a pid that
        has exited answers `OpenProcess` while a handle is still open, so a raw
        creation-time compare would call a killed writer alive. The own
        identity answers "living" exactly while a thread of this process is in
        the call for this attempt (`_CALLS`); otherwise it is exempt. A process
        this one did not record — the slow writer of [other] — always lives.
        """
        if not intent.body_ref or not intent.body_ref.startswith("lease:"):
            return False
        mine = {(ident.pid, ident.created_at) for ident in self._processes}
        lease_id = intent.body_ref[len("lease:"):]
        with _CALLS_LOCK:
            inside = (intent.intent_id, lease_id) in _CALLS
        rows = self._conn.execute(
            "SELECT pid, created_at FROM lease_processes WHERE lease_id=?",
            (lease_id,)).fetchall()
        for row in rows:
            if (row["pid"], row["created_at"]) in mine:
                if inside:
                    return True
                continue
            try:
                state = self._leases.liveness(
                    ifc.ProcessIdentity(int(row["pid"]), row["created_at"]))
            except ifc.InterfaceRefused:
                return True
            if state in ("alive", "unreadable"):
                return True
        return False

    def _field_settle(self, adapter, stored, current):
        """A field write settles by reading the field **first** (review2 W2).

        The field holds what this write meant (`intended_value` is the value's
        digest) = LANDED, whether or not the note is there yet; the note is a
        separate, later write and its absence says nothing about the value. The
        field holds another value and its version has moved = a settled end:
        LANDED AND OVERWRITTEN when our note is on the ticket, NOT_LANDED_CONFLICT
        when it is not, naming the version found — and nothing is sent again.
        Only "the version is still the expected one and the value is not ours"
        leaves the lookup, the listing and the settle window to decide, which is
        the one case a resend may write.
        """
        field = _field_name(stored)
        if not field:
            return None
        try:
            view = adapter.read_field(stored.target, field)
        except Exception:
            return None        # the lookup decides, and doubt if it cannot
        value = getattr(view, "value", None)
        version = getattr(view, "version", None)
        ours = value is not None and body_hash(value) == stored.intended_value
        if ours:
            self._ensure_note(adapter, stored)
            found = ifc.Found(stored.key,
                              "field:%s:%s" % (stored.target, field), "field",
                              body_hash=body_hash(value))
            return self._land(stored, found, current,
                              "the field holds the value this write meant")
        if stored.expected_version is not None \
                and version != stored.expected_version:
            if self._listing(adapter, stored):
                return self._settled_end(stored, current, "overwritten",
                                     "LANDED AND OVERWRITTEN: the note is on "
                                     "the ticket and the field holds another "
                                     f"value (version {version!r}): nothing is "
                                     "sent again")
            return self._settled_end(
                stored, current, "not_landed_conflict:%s" % (version,),
                "NOT_LANDED_CONFLICT: the field moved from "
                f"{stored.expected_version!r} to {version!r} without the value "
                "this write meant, and without a note of ours: nothing is sent "
                "again, and nobody's value was destroyed")
        return None

    def _ensure_note(self, adapter, stored):
        """A write found LANDED without its note gets the note, once (review2 W2).

        A field write's value and a status write's state are the evidence; the key
        lives in a note comment written **after** them, and a process or a reply
        that died between the two leaves the write without its note. The writer
        posts it here — through the gate, under the intent's own key, once — and a
        settle that finds the note already there posts none, so a kill between the
        note and the row costs nothing.

        r28: True when the note stands after the call; False when the kind needs
        one and it could not be posted (the caller keeps the doubt rather than
        confirming an act whose record is missing).
        """
        if stored.kind not in ("field_write", "status_write"):
            return True
        try:
            if self._listing(adapter, stored, poll=True):
                return True
            adapter.comment(stored.target, _own_note(stored), stored.key)
        except Exception:
            # the note is not the write: a failure here is no doubt about the
            # value, and the next settle tries again (the listing decides)
            return False
        return True

    def _settled_end(self, stored, current, read_back, why):
        """A settled end that is not a landing: CONFIRMED, and never sent again.

        A conflict is **not** a landing (review2 A8): its row's outcome is
        `NOT_LANDED_CONFLICT`, so a reader who asks "landed?" is not told yes by a
        row whose `read_back` says the field moved without our value.
        """
        outcome = ("NOT_LANDED_CONFLICT"
                   if str(read_back).startswith("not_landed_conflict")
                   else ("REFUSED" if str(read_back).startswith("not ours:")
                         else "LANDED"))
        return self._overwritten(stored, current, read_back=read_back, why=why,
                                 outcome=outcome)

    def _overwritten(self, stored, current, read_back="overwritten", why=None,
                     outcome="LANDED"):
        """LANDED AND OVERWRITTEN: the write landed, and another value stands now.

        The key's note is on the ticket, so the write happened; the field holds
        somebody else's value, so writing again would destroy it. The intent is
        CONFIRMED with a LANDED row whose `read_back` says `overwritten`: a
        settled end, and `send` returns it instead of sending anything.
        """
        with self._writing("settle") as conn:
            row = conn.execute("SELECT state FROM remote_write_intents WHERE "
                               "intent_id=?", (stored.intent_id,)).fetchone()
            if row is None:
                raise RemoteWriteRefused("settle", ifc.ARGUMENT_MISSING,
                                         "the intent row is gone")
            if row["state"] == "CONFIRMED":
                return WriteOutcome(stored._replace(state="CONFIRMED"),
                                    self.result(stored.intent_id), False,
                                    "already confirmed")
            if current is None:
                conn.execute(
                    "INSERT INTO remote_write_results(intent_id, outcome, "
                    "read_back, body_hash, written_at, confirmed_at, "
                    "reconcile_seq) VALUES(?, ?, ?, ?, ?, ?, 0)",
                    (stored.intent_id, outcome, read_back, stored.body_hash,
                     self._now(), self._now()))
            else:
                conn.execute(
                    "UPDATE remote_write_results SET outcome=?, "
                    "read_back=?, body_hash=?, written_at=COALESCE(written_at, "
                    "?), confirmed_at=? WHERE intent_id=?",
                    (outcome, read_back, stored.body_hash, self._now(),
                     self._now(), stored.intent_id))
            cursor = conn.execute(
                "UPDATE remote_write_intents SET state='CONFIRMED' WHERE "
                "intent_id=? AND state IN ('INTENDED', 'WRITTEN', "
                "'OUTCOME_UNKNOWN')", (stored.intent_id,))
            if cursor.rowcount != 1:
                raise RemoteWriteRefused("settle", ifc.ILLEGAL_TRANSITION,
                                         "the intent moved under the "
                                         "confirmation")
            landed = self._result(conn.execute(
                "SELECT * FROM remote_write_results WHERE intent_id=?",
                (stored.intent_id,)).fetchone())
        return WriteOutcome(stored._replace(state="CONFIRMED"), landed, False,
                            why or ("LANDED AND OVERWRITTEN: the key is on the "
                                    "ticket and the field holds another value; "
                                    "nothing is sent again"))

    def _not_found(self, adapter, stored, lease, current,
                   uses_listing=False):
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
            _lookup(adapter, stored)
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
        if uses_listing:
            again = self._listing(adapter, stored)
            if again is None:
                return self._doubt(stored, "the listing failed on the second "
                                           "look: in doubt", current)
            if again:
                return self._doubt(stored, "the listing shows it, the lookup "
                                           "does not yet: in doubt", current)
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
    def restored(self, call="send"):
        """(unaccepted marker, restored seq, drill) for this store, or Nones."""
        import resume
        try:
            marker = resume.restore_state(self._conn)
        except Exception as exc:
            raise RemoteWriteRefused(
                call, getattr(exc, "code", None) or ifc.SCHEMA_REFUSED,
                f"the restore marker cannot be read: {type(exc).__name__}: {exc}"
            ) from None
        if marker.get("state") in (None, "none"):
            return None, None, None
        return (marker if marker.get("state") == "unaccepted" else None,
                int(marker.get("restored_seq") or 0), marker.get("drill"))

    def send(self, adapter, call, *, kind, target, body="", key=None,
             ticket_key=None, run_id=None, key_placement="comment:last-line",
             ttl_seconds=60, expected_version=None, state=None,
             call_checks_history=False):
        """One write. Withdraw only on the gate's own refusal before entry;
        every other failure is doubt, and after entry this never raises.

        Two rules of a restored store (4.3 S2 R11): while its restore is not
        accepted nothing is sent at all, and once it is, a write that would be
        *new* or a *retry* looks the key up first — an object already there is
        settled from what was read, never sent a second time.
        """
        self._require_gated(adapter, "send")
        if not callable(call):
            raise RemoteWriteRefused("send", ifc.ARGUMENT_MISSING,
                                     "the call is not callable")
        if kind == "field_write" and expected_version is None:
            raise RemoteWriteRefused(
                "send", ifc.ARGUMENT_MISSING,
                "a field write stands on the version it read: pass "
                "expected_version, or nothing is begun and nothing is sent")
        # A status write's body is the state it sets, and its settle reads the
        # ticket back, so a transition that landed while the search lags is never
        # called absent and never sent twice. A caller that sets
        # `call_checks_history=True` declares that its own call reads the
        # platform's history first and never makes a transition that is already
        # there: then no intended state is stored and no state rule applies, in
        # send, settle and reconcile alike, so a platform whose proof is a note
        # (not the state text) is not kept in doubt for ever. The default,
        # False, is the state rule. Either way, another value for one stored key
        # is refused.
        status = (kind == "status_write"
                  and isinstance(adapter, outbound_gate.GatedTrackerAdapter))
        before = None
        intended = (state if kind == "status_write" and state is not None
                    else (body if status and not call_checks_history else None))
        if status and not call_checks_history:
            try:
                before = getattr(adapter.read_ticket(target), "state", None)
            except Exception:
                before = None
            if before is None:
                # D2: with the state rule on, a state that cannot be read means
                # nothing is begun and nothing is sent; the call may be tried
                # again (it changed nothing)
                raise RemoteWriteRefused(
                    "send", ifc.ADAPTER_UNKNOWN,
                    f"the state of {target!r} before the write could not be "
                    f"read, so its settle could not tell a landing from another "
                    f"transition: nothing is begun and nothing is sent")
        stand_version = (expected_version if kind == "field_write"
                         else (before if kind == "status_write" else None))
        if isinstance(ttl_seconds, bool) or not isinstance(
                ttl_seconds, (int, float)) or not math.isfinite(
                    float(ttl_seconds)) or ttl_seconds <= 0:
            raise RemoteWriteRefused("send", ifc.ARGUMENT_MISSING,
                                     "ttl_seconds must be a positive number")
        unaccepted, restored_after, drill = self.restored()
        if unaccepted is not None:
            raise RemoteWriteRefused(
                "send", ifc.POLICY_REFUSED,
                f"the store holds a restore that has not been accepted "
                f"({drill}): nothing is sent from it. accept_restored records "
                f"the act, then reconcile and adopt settle what is there")
        with self.holding(ttl_seconds) as lease:
            outer, self._held_owner = self._held_owner, lease.owner_id
            try:
                # r23 (3): the lease this act was opened under is checked before
                # anything is begun -- a lease lost in the middle stops the act
                self._require_lease("send")
                intent, mode, result = self.begin(
                    adapter, kind, target, body=body, key=key,
                    ticket_key=ticket_key, run_id=run_id,
                    key_placement=key_placement,
                    expected_version=stand_version, intended=intended,
                    state_before=before, store_intended=not call_checks_history)
                if mode == "confirmed":
                    return WriteOutcome(intent, result, False,
                                        "already confirmed; the stored result")
                if mode in ("doubt", "landed"):
                    return self.settle(adapter, intent, lease,
                                       state=intended)
                # r20 (9): a retry always looks the key up first -- a late
                # attempt may have landed after NOT_FOUND, and a blind resend
                # makes two objects for one key
                if mode == "retry" or (restored_after is not None
                                       and mode == "new"):
                    looked = self._settle_from_lookup(adapter, intent, lease,
                                                      mode)
                    if looked is not None:
                        return looked
                intent = self.claim(intent, lease)
                try:
                    # r23 (3): and once more before the host is asked; nothing
                    # has gone out yet, so the claim is withdrawn and nothing is
                    # claimed about the platform
                    self._require_lease("send")
                except RemoteWriteRefused:
                    self._withdraw(intent)
                    raise
                watched, entered = self._watch(adapter, "send")
                answered = None
                try:
                    with _in_call(intent, lease):
                        answered = call(watched, intent.key)
                except BaseException as exc:
                    if isinstance(exc, outbound_gate.OutboundGateRefused) \
                            and not entered:
                        self._withdraw(intent)
                        raise RemoteWriteRefused(
                            "send", exc.code,
                            f"the gate refused the write ({exc.reason}); "
                            f"nothing left") from None
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        self._doubt(intent, f"the call raised "
                                            f"{type(exc).__name__}: in doubt")
                        raise
                    return self._after(intent, lease, adapter,
                                       raised=type(exc).__name__,
                                       state=intended)
                if not entered:
                    return self._doubt(
                        intent, "the call returned without entering the "
                                "watched adapter: it may have used another, so "
                                "this is in doubt")
                return self._after(intent, lease, adapter, state=intended,
                                   answered=answered)
            finally:
                self._held_owner = outer

    def _settle_from_lookup(self, adapter, intent, lease, mode):
        """A restored store looks the key up before it writes (R11).

        The same reading `settle` makes, so a send can never be weaker than a
        settle: found and the same = settled from what was read, nothing sent;
        surely absent = None, so the caller writes; everything else = in doubt,
        nothing sent, with the reason.
        """
        stored = self.result(intent.intent_id)
        if _answer_required(adapter, intent) and not str(
                getattr(stored, "read_back", "") or "").strip():
            # r22: an unanswered write is sent again, never settled from a
            # look-up that cannot tell a landed DELETE from a stale absence
            return None
        reading = self.look_at(adapter, intent, demand_target=True)
        if reading.verdict == "absent":
            return None
        if reading.verdict == "found":
            if not reading.compared:
                return self._doubt(
                    intent, "the object is there but its content hash was not "
                            "read, so it cannot be told from this write: the "
                            "adapter must deliver body_hash, and nothing is "
                            "sent", stored)
            return self._land(intent, reading.found, stored,
                              "found by its key after a restore: not sent again")
        return self._doubt(intent, f"{reading.why} ({mode}): in doubt, nothing "
                                   f"is sent", stored)

    def _after(self, intent, lease, adapter, raised=None, state=None,
               answered=None):
        """The call returned: mark it, then the lookup decides — never raise."""
        note = f" (the call raised {raised})" if raised else ""
        try:
            # r22: the platform's own answer is kept in the row's `read_back` --
            # no table, no second marker -- so a look-up that runs later can tell
            # "the platform answered" from "nobody answered yet". Only a host
            # that needs the answer writes it; GitHub's rows are untouched.
            answer = (_answer_of(answered)
                      if _answer_required(adapter, intent) else None)
            self._returned(intent, read_back=answer)
        except RemoteWriteRefused as exc:
            return self._doubt(intent, f"the return mark could not be written "
                                       f"({exc.code}): in doubt")
        try:
            outcome = self.settle(adapter, intent, lease, state=state)
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code in (ifc.LEASE_HELD, ifc.LEASE_NOT_HELD, ifc.LEASE_INVALID,
                        ifc.LOCK_HELD):
                # r24: the host was already asked -- the write went out and a
                # lease that ended before the landing cannot un-send it
                return self._doubt(
                    intent, "the lease ended before the landing: the write was "
                            "sent and is not confirmed; the next sweep reads it "
                            "back")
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

    def _settled(self, intent):
        result = self.result(intent.intent_id)
        return result is not None and result.outcome == "NOT_FOUND"

    def sweep_order(self, keys=None):
        """Oldest unsettled first, the settled NOT_FOUND intents last.

        The one order of a sweep (r20 (12)): `reconcile` and the tick's own
        `settle_writes` both take it from here, so rows that ended NOT_FOUND
        cannot keep a newer intent out of every tick.
        """
        rows = [intent for intent in self.pending()
                if keys is None or intent.key in keys]
        rank = lambda intent: (intent.created_at, intent.intent_id)
        return (sorted((one for one in rows if not self._settled(one)),
                       key=rank)
                + sorted((one for one in rows if self._settled(one)),
                         key=rank))

    def reconcile(self, adapter, keys=None):
        """One intent, one lease: an intent that takes long cannot starve the
        rest, and a sweep longer than a lease still finishes."""
        self._require_gated(adapter, "reconcile")
        outcomes = []
        for intent in self.sweep_order(keys):
            try:
                with self.holding() as lease:
                    self._held_owner = lease.owner_id
                    try:
                        outcomes.append(self.settle(adapter, intent, lease))
                    finally:
                        self._held_owner = None
            except RemoteWriteRefused as exc:
                # The store's own code and words travel with the refusal (r30):
                # "refused while settling (lease_held)" says a lease, never
                # *why* -- a living child's pid, an unreadable one, an end time
                # -- and a reading that cannot say why is a guess.
                outcomes.append(WriteOutcome(
                    intent, self.result(intent.intent_id), False,
                    "refused while settling (%s%s); the sweep goes on"
                    % (exc.code, (": " + str(exc.detail)) if exc.detail else "")))
            except Exception as exc:
                outcomes.append(WriteOutcome(
                    intent, self.result(intent.intent_id), False,
                    f"could not settle ({type(exc).__name__}); the sweep goes "
                    f"on"))
        return outcomes

    # -- drift -------------------------------------------------------------
    def _own_account(self, adapter):
        """The account our writes are made as: the tracker's own answer (LED-4#0).

        `bot_account` (the constructor argument) is an explicit override for a
        caller that already knows it; nothing in production passes one. The
        account is otherwise what the adapter is *authenticated as* — the
        shipped Jira adapter's `principal_account`, asked once per process, so a
        tick reads nothing twice. `None` means it cannot be known: a keyless
        object then cannot be told ours from another's, and the drift says so
        instead of finding nothing.
        """
        if self.bot_account is not None:
            return str(self.bot_account)
        ask = getattr(adapter, "principal_account", None)
        if not callable(ask):
            return None
        try:
            return str(ask() or "").strip() or None
        except Exception:                      # noqa: BLE001 - unknown, no guess
            return None

    def drift(self, adapter, ticket_key):
        """What the remote holds that this store has no intent row for.

        A listing that failed or came back as something other than a list is
        **not read** (`listing:not-checked`), and an empty listing is not the
        same thing: it is an honest ticket with no comments and counts as read —
        unless this store holds a written object for that ticket, which an empty
        listing contradicts (`listing:emptied`, not read). `LISTING_UNREAD` is
        that closed list; `NOT_AN_ANSWER` is the part of it that is no answer at
        all (a failed listing, an unreadable identity), which a restored act may
        not be spent on.

        A keyless object is judged against the account our writes go as, never a
        config word (`_own_account`): one of ours without a key is
        `comment:no-key`, another account's is ordinary, and an account that
        cannot be read is `comment:identity-unknown` — not checked, never
        "nothing found". Under one login (`owner_account` is that same account)
        nothing can be attributed: one `comment:owner-account` state says so,
        never a finding per ordinary comment (LED-4#0, r24).
        """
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
        if _comments(comments) is None:
            return [Drift("", str(ticket_key), "listing:not-checked",
                          "the listing is not a list of comments; nothing is "
                          "clean")]
        if not comments:
            written = [one for one in self.intents()
                       if one.kind == "comment"
                       and one.state in ("WRITTEN", "CONFIRMED")
                       and str(ticket_key) in (str(one.target or ""),
                                               str(one.ticket_key or ""))]
            if written:
                # an act after the restore saying the object was deleted is not
                # contradicted by the row it settles (r7, b1)
                import resume
                settled = resume.set_aside(self._conn)
                left = [one for one in written if one.key not in settled]
                if left:
                    keys = [one.key for one in left]
                    return [Drift(
                        keys[0], str(ticket_key), "listing:emptied",
                        "the listing is empty and this store wrote %s for it: "
                        "set_aside(<key>, actor, reason, witness=<ticket>) "
                        "settles a comment deleted on the tracker, then "
                        "reconcile" % ", ".join(keys[:3]))]
            return []
        by_key = {}
        own = self._own_account(adapter)
        owner = str(self.owner_account or "").strip()
        shared = bool(own and owner and own.casefold() == owner.casefold())
        identity_unknown = False
        unattributable = False
        for comment in comments:
            key = getattr(comment, "key", None)
            remote_id = str(getattr(comment, "comment_id", ""))
            if not key:
                author = getattr(comment, "author_id", None)
                if shared:
                    # one login: a keyless object the credential's own account
                    # wrote may be the owner's ordinary comment — one named
                    # state. Another person's keyless comment is ordinary: the
                    # shared account says nothing about it (J-c, r26)
                    if author == own:
                        unattributable = True
                elif own is not None and author == own:
                    findings.append(Drift("", remote_id, "comment:no-key",
                                          "an object by the harness's own "
                                          "account without a key"))
                elif own is None:
                    identity_unknown = True
                continue
            if isinstance(key, str) and key.startswith(KEY_PREFIX):
                by_key.setdefault(key, []).append(remote_id)
        for key, remote_ids in by_key.items():
            if key.startswith(ANCHOR_KEY_PREFIX):
                # the chain head's own comment: anchor.py posts and confirms it,
                # so it has no intent row here and is never an orphan of this
                # path. Named once, with an empty key, so nothing is hidden.
                findings.append(Drift("", remote_ids[0], "comment:anchor-key",
                                      "an anchor comment belongs to anchor.py; "
                                      "it is not a remote write of this path"))
                continue
            if len(remote_ids) > 1:
                findings.append(Drift(key, ",".join(remote_ids),
                                      "comment:duplicate",
                                      f"{len(remote_ids)} objects carry one key"))
            if self.intent_by_key(key) is None:
                findings.append(Drift(key, remote_ids[0], "comment:no-intent",
                                      "the object carries a key with no intent "
                                      "row: written outside this path"))
        if unattributable:
            findings.append(Drift("", "", OWNER_ACCOUNT_SHARED,
                                  OWNER_ACCOUNT_WHY))
        if identity_unknown:
            # an object with no key that might be ours: the account our writes
            # go as could not be read, so the judgement was not made — named,
            # never "nothing found" (LED-4#0)
            findings.append(Drift("", "", "comment:identity-unknown",
                                  "the tracker's own account cannot be read, so "
                                  "a keyless object cannot be told ours from "
                                  "another's: not checked"))
        return findings

    # -- adopt: the way out of a restore that removed a row ------------------
    @staticmethod
    def _witness_reads(adapter, ticket):
        """The witness must be readable in this very call: both of its reads.

        A `read_ticket` that answers nothing (None) is no ticket view: an
        adapter that cannot say which ticket it read cannot vouch for one.
        """
        for name in ("read_ticket", "read_comments"):
            reader = getattr(adapter, name, None)
            if not callable(reader):
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"the adapter has no {name}; an act needs a witness ticket "
                    f"the tracker answers for")
            try:
                got = reader(ticket)
            except ifc.InterfaceRefused as exc:
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"the witness {ticket} cannot be read ({name} answered "
                    f"{exc.code}): an act needs a witness the tracker still "
                    f"answers for, or it cannot tell a failure from an "
                    f"absence") from None
            except Exception as exc:
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"the tracker does not answer ({name} raised "
                    f"{type(exc).__name__}): the witness cannot be read, so "
                    f"nothing is set aside") from None
            if name == "read_ticket" and not isinstance(got, ifc.TicketView):
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"the witness {ticket} cannot be read (read_ticket answered "
                    f"{type(got).__name__}, not a ticket view): an act needs a "
                    f"witness the tracker answers for")

    def _witness_listing(self, adapter, witness):
        """The witness ticket's own listing, as a list, or a refusal."""
        reader = getattr(adapter, "read_comments", None)
        if not callable(reader):
            raise RemoteWriteRefused(
                "aside", ifc.ADAPTER_UNKNOWN,
                f"the adapter cannot list {witness}; an act needs a witness "
                f"ticket the tracker answers for")
        try:
            listing = reader(witness)
        except Exception as exc:
            raise RemoteWriteRefused(
                "aside", ifc.ADAPTER_UNKNOWN,
                f"the tracker does not answer (the listing of {witness} raised "
                f"{type(exc).__name__}): a failure is not an absence, so "
                f"nothing is set aside") from None
        if _comments(listing) is None:
            raise RemoteWriteRefused(
                "aside", ifc.ADAPTER_UNKNOWN,
                f"the listing of {witness} is not a list of comments; nothing "
                f"is set aside")
        return listing

    def _ticket_gone(self, adapter, what):
        """Both of the ticket's own reads refuse, and nothing else failed."""
        for name in ("read_ticket", "read_comments"):
            reader = getattr(adapter, name, None)
            if not callable(reader):
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"the adapter has no {name}, so it cannot show that {what} "
                    f"is gone")
            try:
                reader(what)
            except ifc.InterfaceRefused:
                continue
            except Exception as exc:
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"the tracker does not answer ({name} raised "
                    f"{type(exc).__name__}): a failure is not an absence, so "
                    f"nothing is set aside") from None
            raise RemoteWriteRefused(
                "aside", ifc.POLICY_REFUSED,
                f"{what} can still be read ({name} answered): reconcile reads "
                f"it, and an act settles only what is gone")

    def _key_ticket(self, what):
        """The ticket a key is judged from: the finding's, then its row's.

        A reconcile records where it saw a key stand; that is the ticket whose
        listing decides whether the object is gone, whatever witness the caller
        names (r7, c1). Without a finding, a row this store holds names its own
        target; without either, no act can tell where the object could be.
        """
        import resume
        try:
            marker = resume.restore_state(self._conn)
            found = resume.since_restore(
                self._conn, marker.get("restored_seq") or 0)["found"]
        except resume.ResumeRefused as exc:
            raise RemoteWriteRefused(
                "aside", exc.code,
                f"the reconciles cannot be read: {exc.detail or ''}") from None
        for one in reversed(found):
            if str(one.get("key") or "") == what and one.get("ticket"):
                return str(one["ticket"])
        row = self._conn.execute(
            "SELECT target FROM remote_write_intents WHERE key=?",
            (what,)).fetchone()
        if row is not None and row["target"]:
            return str(row["target"])
        return None

    def _ticket_reads_refuse(self, adapter, ticket):
        """True when both of the ticket's own reads refuse (nothing else does)."""
        try:
            self._ticket_gone(adapter, ticket)
        except RemoteWriteRefused as exc:
            if exc.code == ifc.POLICY_REFUSED:
                return False           # it can still be read
            raise
        return True

    def _key_gone(self, adapter, what, witness):
        """The lookup says missing and the finding's ticket does not carry it."""
        ticket = self._key_ticket(what)
        if ticket is None:
            raise RemoteWriteRefused(
                "aside", ifc.ARGUMENT_MISSING,
                f"no ticket is recorded for {what}: reconcile the ticket it may "
                f"stand on first, so the finding names where it stands")
        listing = None
        if self._ticket_reads_refuse(adapter, ticket):
            listing = None             # its ticket is gone: nothing can carry it
        else:
            listing = self._witness_listing(adapter, ticket)
            twins = [one for one in listing
                     if getattr(one, "key", None) == what]
            if len(twins) > 1:
                raise RemoteWriteRefused(
                    "aside", ifc.POLICY_REFUSED,
                    f"{len(twins)} objects carry {what}: delete all but one on "
                    f"the tracker, then reconcile")
        try:
            found = adapter.lookup_by_key(what)
        except ifc.InterfaceRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"the lookup before setting {what} aside answered "
                    f"{exc.code}: an act needs an adapter that can show the "
                    f"object is gone") from None
        except Exception as exc:
            raise RemoteWriteRefused(
                "aside", ifc.ADAPTER_UNKNOWN,
                f"the tracker does not answer (the lookup raised "
                f"{type(exc).__name__}): a failure is not an absence, so "
                f"nothing is set aside") from None
        else:
            if not getattr(found, "body_hash", None):
                raise RemoteWriteRefused(
                    "aside", ifc.ADAPTER_UNKNOWN,
                    f"{what} is still there ({getattr(found, 'remote_id', '')}) "
                    f"and its content hash was not read: adopt cannot record it, "
                    f"and set_aside is for what is gone. The adapter must "
                    f"deliver body_hash, then reconcile")
            raise RemoteWriteRefused(
                "aside", ifc.POLICY_REFUSED,
                f"{what} is still there ({getattr(found, 'remote_id', '')}): "
                f"adopt it, and set_aside is for what is gone")
        if listing is not None and any(getattr(one, "key", None) == what
                                       for one in listing):
            raise RemoteWriteRefused(
                "aside", ifc.POLICY_REFUSED,
                f"{what} is in the listing of {ticket}: the tracker answers for "
                f"it, so reconcile reads it instead")

    def set_aside(self, adapter, what, actor, reason, witness=None):
        """One act: this ticket is gone, or this object was deleted on purpose.

        A failure is not an absence. A tracker that times out or answers 403
        proves nothing, and the frozen interface has no code for "no such
        ticket", so the act needs a **witness**: another ticket whose own reads
        (`read_ticket`, `read_comments`) answer in this same call while `what`
        refuses with `InterfaceRefused` in both. Any other exception is "the
        tracker does not answer", and nothing is set aside. For a key the lookup
        answers `KEY_LOOKUP_MISSING` and the witness's listing does not carry it.
        A 403 looks the same as a 404 from here: this is Detect, never proof. The
        event names the witness, and only an act later than the latest restore
        counts (a later restore is a later history).
        """
        self._require_gated(adapter, "set_aside")
        what = _text(what, "aside", "what")
        actor = _text(actor, "aside", "actor")
        reason = _text(reason, "aside", "reason")
        if witness is None:
            raise RemoteWriteRefused(
                "aside", ifc.ARGUMENT_MISSING,
                "an act needs a witness: any ticket the tracker answers for, "
                "also a new one, can be the witness, so a failure can be told "
                "from an absence")
        witness = _text(witness, "aside", "witness")
        if _same_ticket(witness, what):
            raise RemoteWriteRefused(
                "aside", ifc.ARGUMENT_MISSING,
                f"the witness is another ticket: one that is not the thing set "
                f"aside ({what})")
        self._witness_reads(adapter, witness)
        if what.startswith(KEY_PREFIX):
            self._key_gone(adapter, what, witness)
        else:
            self._ticket_gone(adapter, what)
        import ledger as ledger_module
        store = ledger_module.Ledger.open(self.path)
        try:
            conn = store.connection()
            with store.unit(conn):
                revision = store.current_revision(conn, "set_aside", what)
                store.append(conn, ifc.Event(
                    event_id="set_aside:%s:%d" % (what, revision + 1),
                    kind="decision", entity_type="set_aside",
                    entity_id=what, at=self._now(),
                    payload={"what": what, "actor": actor,
                             "witness": witness, "reason": reason}), revision)
        finally:
            store.close()
        return what

    def adopt(self, adapter, key, ticket, actor, reason):
        """Record an object found by its key, writing nothing to the remote.

        A restore can remove the intent row of a write that landed, and then the
        key is the only thing that finds the object again (`drift` says so). This
        is the one act that puts a row back: it reads the object again by its
        key, and one unit writes the intent and the result from what was read.
        It never sends anything, and it refuses a key with no object, two
        objects, an object whose content hash was not read, and a key that
        already has a row: a guess is not an adoption.

        What is taken in is an object **our own account wrote** (LED-4#0: the
        account the adapter is authenticated as), the object **the ticket lists
        and the key finds are the same** one (id and content), and the stored
        kind is **the kind of the write** — the key's own family where the
        object's kind cannot tell them apart — so the honest repeat of that write
        finds its row confirmed. A code host is read through its own fields where
        it states no content hash (a pull request's number and branch), and a
        store whose restore has not been accepted adopts nothing (`send`'s rule).
        """
        self._require_gated(adapter, "adopt")
        key = _text(key, "adopt", "key")
        ticket = _text(ticket, "adopt", "target")
        actor = _text(actor, "adopt", "actor")
        reason = _text(reason, "adopt", "reason")
        if not key.startswith(KEY_PREFIX) or len(key) == len(KEY_PREFIX):
            raise RemoteWriteRefused("adopt", ifc.INTENT_KEY_REQUIRED,
                                     f"a key is {KEY_PREFIX}<intent id>")
        if key.startswith(ANCHOR_KEY_PREFIX):
            raise RemoteWriteRefused(
                "adopt", ifc.POLICY_REFUSED,
                "an anchor comment belongs to anchor.py; it has no intent row on "
                "this path, and nothing is adopted")
        if self.intent_by_key(key) is not None:
            raise RemoteWriteRefused(
                "adopt", ifc.REQUEST_ID_REUSED,
                f"the key {key} already has a row; nothing is adopted")
        unaccepted, _seq, drill = self.restored("adopt")
        if unaccepted is not None:
            raise RemoteWriteRefused(
                "adopt", ifc.POLICY_REFUSED,
                f"the store holds a restore that has not been accepted "
                f"({drill}): nothing is adopted from it. accept_restore records "
                f"the act, then reconcile and adopt settle what is there")
        family = kind_for_key(key)
        host = isinstance(adapter, outbound_gate.GatedCodeHost)
        if host:
            read = self._adopt_host(adapter, key, ticket, family)
        else:
            read = self._adopt_tracker(adapter, key, ticket, family)
        kind, digest, remote_id, target, ticket_key, note = read
        if side_of(key, kind) != ("code_host" if host else "tracker"):
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"the key {key} names a {kind} whose object does not stand on "
                f"this adapter: nothing is adopted")
        intent_id = key[len(KEY_PREFIX):]
        placement = ("comment:last-line"
                     if kind in ("comment", "page", "status_write",
                                 "plan_publish", "approval")
                     else "object:body")
        intent = Intent(intent_id=intent_id, key=key, kind=kind,
                        state="CONFIRMED", target=target,
                        key_placement=placement, ticket_key=ticket_key,
                        run_id=None, body_hash=digest, body_ref=None,
                        created_by=actor, created_at=self._now())
        read_back = f"adopted by {actor}: {reason}" + (f"; {note}" if note else "")
        # the row, its result and the act's event are one unit: a kill between
        # them would leave a row no event vouches for (r6, v6)
        import ledger as ledger_module
        store = ledger_module.Ledger(conn=self._conn)
        with self._writing("adopt") as conn:
            if conn.execute("SELECT 1 FROM remote_write_intents WHERE key=?",
                            (key,)).fetchone() is not None:
                raise RemoteWriteRefused(
                    "adopt", ifc.REQUEST_ID_REUSED,
                    f"the key {key} was claimed by another writer: nothing is "
                    f"adopted")
            conn.execute(
                "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
                "target, key_placement, ticket_key, run_id, body_hash, "
                "body_ref, created_by, created_at) VALUES(?, ?, ?, 'WRITTEN', "
                "?, ?, ?, NULL, ?, NULL, ?, ?)",
                (intent_id, key, kind, target, intent.key_placement, ticket_key,
                 digest, actor, intent.created_at))
            conn.execute(
                "INSERT INTO remote_write_results(intent_id, outcome, "
                "remote_id, read_back, body_hash, written_at, confirmed_at, "
                "reconcile_seq) VALUES(?, 'LANDED', ?, ?, ?, ?, ?, 0)",
                (intent_id, remote_id, read_back, digest, intent.created_at,
                 intent.created_at))
            changed = conn.execute(
                "UPDATE remote_write_intents SET state='CONFIRMED' WHERE "
                "intent_id=? AND state='WRITTEN'", (intent_id,))
            if changed.rowcount != 1:
                raise RemoteWriteRefused(
                    "adopt", ifc.ILLEGAL_TRANSITION,
                    "the row moved under the adoption; nothing is adopted")
            revision = store.current_revision(conn, "remote_write", intent_id)
            store.append(conn, ifc.Event(
                event_id="adopt:%s:1" % intent_id, kind="decision",
                entity_type="remote_write", entity_id=intent_id,
                at=intent.created_at,
                payload={"action": "adopt", "key": key, "ticket": ticket,
                         "actor": actor, "reason": reason, "kind": kind,
                         "remote_id": remote_id}),
                revision)
        return intent

    def _key_object(self, adapter, key):
        """The object the key alone finds, or a typed refusal."""
        try:
            found = adapter.lookup_by_key(key)
        except ifc.InterfaceRefused as exc:
            code = (exc.code if exc.code in (ifc.KEY_LOOKUP_MISSING,
                                             ifc.DUPLICATE_EVENT)
                    else ifc.ADAPTER_UNKNOWN)
            raise RemoteWriteRefused(
                "adopt", code,
                f"the lookup answered {exc.code}: nothing is adopted") from None
        except Exception as exc:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"the lookup failed ({type(exc).__name__}): nothing is "
                f"adopted") from None
        if getattr(found, "key", None) != key:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                "the lookup answered another key: nothing is adopted")
        return found

    @staticmethod
    def _object_kind(found, adapter, family):
        """The write kind of the object found: the key's family or its own kind."""
        side = ("code_host"
                if isinstance(adapter, outbound_gate.GatedCodeHost) else "tracker")
        found_kind = str(getattr(found, "kind", "") or "")
        mapped = OBJECT_KINDS[side].get(found_kind)
        if mapped is None:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"the key finds an object of kind {found_kind!r}, which no write "
                f"of this build makes: nothing is adopted")
        if family is not None:
            kinds, _uses_listing = _expected(family, adapter)
            if found_kind not in kinds:
                raise RemoteWriteRefused(
                    "adopt", ifc.ADAPTER_UNKNOWN,
                    f"the key names a {family!r} and the object it finds is "
                    f"{found_kind!r}: they are not the same write, so nothing is "
                    f"adopted")
            return family
        return mapped

    def _adopt_tracker(self, adapter, key, ticket, family):
        """A tracker adoption: the ticket's listing, its author, the key's object."""
        reader = getattr(adapter, "read_comments", None)
        try:
            listing = reader(ticket) if callable(reader) else None
        except Exception:
            listing = None
        if _comments(listing) is None:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"{ticket} cannot be listed; without the listing an object "
                f"found twice cannot be told from one: nothing is adopted")
        carrying = [one for one in listing
                    if getattr(one, "key", None) == key]
        if len(carrying) != 1:
            raise RemoteWriteRefused(
                "adopt", ifc.DUPLICATE_EVENT if carrying else
                ifc.KEY_LOOKUP_MISSING,
                f"{len(carrying)} objects carry {key} on {ticket}; an adoption "
                f"needs exactly one: delete all but one on the tracker, then "
                f"reconcile")
        listed = carrying[0]
        listed_id = str(getattr(listed, "comment_id", "") or "")
        found = self._key_object(adapter, key)
        if str(getattr(found, "remote_id", "")) != listed_id:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"{ticket} lists {listed_id or 'an object'} for {key} and the "
                f"key finds {getattr(found, 'remote_id', None) or 'none'}: they "
                f"are not the same object, so nothing is adopted")
        digest = getattr(found, "body_hash", None)
        if not digest:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                "the object was found but its content hash was not read: an "
                "adoption needs the content to tell this object from another, "
                "so the adapter must deliver body_hash, and nothing is adopted")
        own = self._own_account(adapter)
        if not own:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"the account these writes go as cannot be read, so whether "
                f"{listed_id or 'the object'} on {ticket} is ours cannot be "
                f"told: nothing is adopted")
        author = str(getattr(listed, "author_id", "") or "").strip()
        if not author:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"{listed_id or 'the object'} on {ticket} states no author, so "
                f"whether it is ours cannot be told: nothing is adopted")
        if author.casefold() != own.casefold():
            raise RemoteWriteRefused(
                "adopt", ifc.POLICY_REFUSED,
                f"{listed_id or 'the object'} on {ticket} was written by "
                f"{author!r}, not by the account these writes go as ({own!r}): "
                f"only our own account's object is taken in")
        kind = self._object_kind(found, adapter, family)
        # a field write's hash is of the field's value, never of its note (T6),
        # so its id is the identity; every other kind's hash is the object's
        if kind != "field_write" and not self._same_body(
                adapter, ticket, key, listed, found):
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"the object {listed_id} on {ticket} and the object the key "
                f"finds are not the same content: nothing is adopted")
        return (kind, str(digest), str(found.remote_id), ticket, ticket, "")

    def _same_body(self, adapter, ticket, key, listed, found):
        """Is the listed object the found one, by the content it states?

        The adapter's own read of the ticket (`lookup_on`, when it has one) is
        the comparison the platform itself makes; without it, the listing's body
        is hashed here — the same bytes the adapter hashed for the key.
        """
        reader = getattr(adapter, "lookup_on", None)
        if callable(reader):
            try:
                on = reader(ticket, key)
            except Exception:                  # noqa: BLE001 - not the same thing
                return False
            return (getattr(on, "remote_id", None) == getattr(found, "remote_id",
                                                              None)
                    and getattr(on, "body_hash", None) == getattr(
                        found, "body_hash", None))
        return body_hash(getattr(listed, "body", None) or "") == getattr(
            found, "body_hash", None)

    def _adopt_host(self, adapter, key, ticket, family):
        """A code host adoption: the number's own object, then the key's, one.

        The host names an object by a number (`--ticket`), and states a pull
        request's content by its fields — its number, its head branch, its base
        — never by a body hash. Where it states a hash (an approval, the
        findings list) the hash is the identity; where it does not, the fields it
        does state are, and the row's hash is of them, so nothing here claims a
        content the host never gave.
        """
        text = str(ticket or "").strip()
        if family == "push":
            return self._adopt_branch(adapter, key, text)
        if not text.isdigit() or int(text) <= 0:
            raise RemoteWriteRefused(
                "adopt", ifc.ARGUMENT_MISSING,
                f"a code-host object is named by its number on the host: "
                f"{ticket!r} is not one")
        number = int(text)
        try:
            view = adapter.pr_state(number)
        except ifc.InterfaceRefused as exc:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"{number} cannot be read ({exc.code}): without it the object "
                f"the key finds cannot be told from another, so nothing is "
                f"adopted") from None
        except Exception as exc:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"{number} cannot be read ({type(exc).__name__}): nothing is "
                f"adopted") from None
        found = self._key_object(adapter, key)
        kind = self._object_kind(found, adapter, family)
        digest = getattr(found, "body_hash", None)
        if kind in ("pr_open", "pr_merge"):
            if str(getattr(found, "remote_id", "")) != str(number):
                raise RemoteWriteRefused(
                    "adopt", ifc.ADAPTER_UNKNOWN,
                    f"{number} and the object the key finds "
                    f"({getattr(found, 'remote_id', None) or 'none'}) are not "
                    f"the same pull request: nothing is adopted")
            own = self._own_account(adapter)
            if not own:
                raise RemoteWriteRefused(
                    "adopt", ifc.ADAPTER_UNKNOWN,
                    f"the account these writes go as cannot be read, so "
                    f"whether {number} is ours cannot be told: nothing is "
                    f"adopted")
            author = str(getattr(view, "author_id", "") or "").strip()
            if not author:
                raise RemoteWriteRefused(
                    "adopt", ifc.ADAPTER_UNKNOWN,
                    f"{number} states no author, so whether it is ours cannot "
                    f"be told: nothing is adopted")
            if author.casefold() != own.casefold():
                raise RemoteWriteRefused(
                    "adopt", ifc.POLICY_REFUSED,
                    f"pull request {number} was written by {author!r}, not by "
                    f"the account these writes go as ({own!r}): only our own "
                    f"account's object is taken in")
            if kind == "pr_merge" \
                    and str(getattr(view, "state", "")).lower() != "merged":
                raise RemoteWriteRefused(
                    "adopt", ifc.ADAPTER_UNKNOWN,
                    f"pull request {number} is {getattr(view, 'state', None)!r}, "
                    f"not merged: the merge this key names did not land, so "
                    f"nothing is adopted")
            branch = str(getattr(view, "head_ref", "") or "").strip()
            if not branch:
                raise RemoteWriteRefused(
                    "adopt", ifc.ADAPTER_UNKNOWN,
                    f"the host states no head branch for {number}: a pull "
                    f"request is found by its number and its branch, and nothing "
                    f"is adopted")
            if not digest:
                digest = body_hash(f"pull request {number} on {branch}")
                note = (f"the host states no content hash: pull request "
                        f"{number} on {branch} is the identity it gives")
            else:
                note = f"pull request {number} on {branch}"
            return (kind, str(digest), str(number), str(number), branch, note)
        if not digest:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"the host found the {kind} for {key} but stated no content "
                f"hash, and this kind's identity is its hash: nothing is "
                f"adopted")
        # an approval and the findings check stand on the pull request the key
        # itself names; `ops.adopt` has compared that number with --ticket
        return (kind, str(digest), str(found.remote_id), str(number), None, "")

    def _adopt_branch(self, adapter, key, branch):
        """A push adoption: the branch the key's own tail names, at its head."""
        if not branch:
            raise RemoteWriteRefused(
                "adopt", ifc.ARGUMENT_MISSING,
                "a push is named by the branch it pushed (--ticket)")
        found = self._key_object(adapter, key)
        kind = self._object_kind(found, adapter, "push")
        digest = getattr(found, "body_hash", None)
        if not digest:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"the host found the branch for {key} but stated no content "
                f"hash, and a push's identity is the head it names: nothing is "
                f"adopted")
        remote_id = str(getattr(found, "remote_id", "") or "")
        if remote_id != branch:
            raise RemoteWriteRefused(
                "adopt", ifc.ADAPTER_UNKNOWN,
                f"{branch!r} and the branch the key finds ({remote_id or 'none'!r}) "
                f"are not the same: nothing is adopted")
        return (kind, str(digest), branch, branch, branch,
                f"the branch {branch} is the head the key names")
