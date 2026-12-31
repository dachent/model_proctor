#!/usr/bin/env python3
"""state_commands — the governor's side of the spool (P01: LED-1, LED-2, AUT-1).

`take()` is the real entrance: each request file is handled by itself, so one
bad request never stops another (R1); any fault becomes a refused answer file,
or a named row in the result when no answer is possible. A request that was
stored but has no answer file gets it on the next tick (R2), because the answer
is derived from its row. One tick publishes one snapshot (R10).

A request is applied in three phases when its verb needs the outside world
(R6): a short unit claims it, the network work runs **outside** any
transaction, and a second short unit writes the ledger event and the answer. A
kill between the phases is repaired by the next tick, which repeats the safe
part (a remote-write reconcile looks up by key).

Every part `next`, `reconcile`, the snapshot and the pack read is `read`,
`unreadable` (with the code) or `not_given` — never "none" (R3). `next` takes
only *which tickets* the request asks about; the ticket's state comes from the
ledger, the lane from the imported session, and gating from the register's
holds (R4). Incidents are read from `incidents_store` on this connection, never
the JSON file (R5). Rows and events are UTC; the snapshot file keeps the shape
`state_service` parses (R9).
"""
import dataclasses
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

import grant_register
import incidents_store
import interfaces as ifc
import ledger as ledger_module
import remote_writes
import resume
import state_service

INTERFACE = "StateCommands"
VERBS = ("init", "reconcile", "next")
#: While a restore is not accepted, only these verbs run; every other verb is
#: refused, and a handler verb waits in the spool (r7, point 4).
ALLOWED_UNACCEPTED = ("init", "reconcile")
#: `apply`'s answer when a request is held for the restore's sake.
_HELD = object()
_WAIT = object()          # an entry that did not finish this tick (Q2)
GOVERNOR_ROLE = "governor"
GOVERNOR_ACTOR = "governor"
OPEN_STATES = ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN")
# One closed table: a ticket's state names the action a session would take.
ACTION_OF = {"PLAN_VERIFIED": "code", "CODING": "code", "VERIFY": "verify",
             "REVIEW": "review", "INTEGRATE": "merge"}
WORK_STATES = tuple(ACTION_OF)
ACTIONS = tuple(sorted(set(ACTION_OF.values())))
LANE_SHAPE = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SETTLE_BATCH = 200
#: A writer's reserve is live this long by its file time (rule Q3).
RESERVE_SECONDS = 60
TICK_SECONDS = 20.0
#: The write kinds a comment listing cannot show. They are named once, on the
#: board and in the restore refusal, so nobody reads "complete" as "checked".
NOT_CHECKED = ("push", "pr_open", "pr_merge", "status_write", "label")
NOT_CHECKED_TEXT = ("push, PR, status and label objects are not checked: a "
                    "comment listing cannot show them")


def _read_json_file(path):
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _utc(at=None):
    return str(at) if at is not None else grant_register.utc_now()


class CommandsRefused(RuntimeError):
    """A documented refusal: a code from the interface's list."""

    def __init__(self, call, code, detail=None):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        super().__init__(f"{INTERFACE}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


def _part(read=False, unreadable=None, value=None):
    return {"state": ("read" if read else
                      "unreadable" if unreadable else "not_given"),
            "code": unreadable, "value": value}


def _fields_without_time(request):
    body = state_service.request_body(request)
    body.pop("requested_at", None)
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _storable(value):
    """The text as sent, or None when no store can hold it."""
    try:
        return value if value.strip() and value.encode("utf-8") else None
    except (AttributeError, UnicodeEncodeError):
        return None


def _digest_of(body_text):
    return hashlib.sha256(body_text.encode("utf-8")).hexdigest()


def _answer_identity(request):
    """The session and the loop of a `loop_bind`, for its row's answer (N5).

    A spool row keeps no payload, so a bind whose file is lost after the claim
    would name nobody, and the gate could only guess. The claim writes the two
    names beside the hash, in the row's own answer JSON: no schema moves
    (`core/state_schema.py` is frozen), and a row written before this keeps its
    older answer, which the gate still reads.
    """
    if request.verb != "loop_bind":
        return {}
    payload = request.payload if isinstance(request.payload, dict) else {}
    installed = payload.get("installed")
    installed = installed if isinstance(installed, dict) else {}
    session = installed.get("session_id") or payload.get("session_id")
    loop_id = payload.get("loop_id") or installed.get("state_dir")
    out = {}
    for name, value in (("session", session), ("loop_id", loop_id)):
        if _storable(value) is not None:
            out[name] = value
    return out


class _Queue(dict):
    def add(self, k): self.setdefault(k)
    def discard(self, k): self.pop(k, None)


def _repeatable(exc):
    """True only for a store that is locked, busy, full, or an I/O error (R10).

    Everything else — a binding error, a constraint the arguments break, a
    wrong type — is final: it is answered with its own text, so nothing stays
    "pending" for ever and a leader can act on the answer.
    """
    if isinstance(exc, ifc.InterfaceRefused):
        if exc.code == ifc.LOCK_HELD:
            return True
        text = ("%s %s" % (exc.detail or "", exc)).lower()
        return exc.code == ifc.SCHEMA_REFUSED and any(
            word in text for word in ("disk", "unable to open database",
                                      "readonly", "read-only", "not writable"))
    if isinstance(exc, (OSError, MemoryError)):
        return True
    text = str(exc).lower()
    if isinstance(exc, sqlite3.OperationalError):
        return ("locked" in text or "busy" in text or "disk" in text
                or "i/o" in text or "unable to open database file" in text
                or "readonly" in text or "read-only" in text)
    return False


class StateCommands:
    """The governor's side of the spool.

    `handlers` is how another package applies a verb of its own through this one
    entrance (S2-P12): a mapping `verb -> callable`, given at construction, and
    the closed set of handler verbs is exactly its keys — a verb in neither the
    built-in three nor the mapping refuses as an unknown verb did before.
    `handler(conn, ledger, request)` writes its rows and its ledger event **on the
    connection it is given**, inside the unit that also writes the spool row and
    the answer; it opens nothing, commits nothing and publishes nothing, and an
    `InterfaceRefused` it raises is that request's refused answer (its rows are
    rolled back). `snapshot_parts` names the parts a handler adds to the board:
    `name -> callable(conn)`.

    Everything else is P01's: the same request id twice is the same answer, other
    content under a used id refuses, a kill at any point is repaired by the next
    tick, one bad file stops nobody, and a tick stops at `TICK_SECONDS`.
    """

    def __init__(self, db_path, spool_root, state_root, *, role=GOVERNOR_ROLE,
                 actor=GOVERNOR_ACTOR, ledger=None, register=None, leases=None,
                 writer=None, adapter=None, tracker=None, clock=None,
                 incidents_dir=None, handlers=None, snapshot_parts=None):
        self.db_path = Path(db_path)
        self.spool_root = Path(spool_root)
        self.state_root = Path(state_root)
        self.role = role
        self.actor = actor
        self._clock = clock or grant_register.utc_now
        self._ledger = ledger or ledger_module.Ledger.open(self.db_path)
        self._owns_ledger = ledger is None
        self._conn = self._ledger.connection()
        self._register = register
        self._leases = leases
        self._writer = writer
        self._adapter = adapter
        self._tracker = tracker
        # every verb but the three of this module comes as a handler: it records
        # facts, so it is never refused for the restore's sake — it waits
        self._handlers = dict(handlers or {})
        self._held = set()
        #: what this process held for the restore's sake, each named once
        self.held = []
        self._held_named = set()
        #: received rows whose request file is away, named once per process
        self._gone_named = set()
        # `incidents_dir` is accepted for callers of the earlier shape; the
        # incidents are read from the store on this connection (R5), never from
        # a directory or the JSON file.
        self.incidents_dir = incidents_dir
        # a handler may not carry the name of a built-in verb (review E): two
        # meanings for one verb would make the queue's answer depend on who
        # constructed the object
        overlap = sorted(set(handlers or {}) & set(VERBS))
        if overlap:
            raise ValueError(
                f"a handler may not carry a built-in verb name: {overlap}; "
                f"the built-in verbs are {list(VERBS)}")
        self._snapshot_parts = dict(snapshot_parts or {})
        self._seen = set()
        self._new = []
        self.unsettled = _Queue()
        self._misses = {}
        self._paths = {}
        #: the answer files the last listing saw, and the request names per
        #: folder: one listing decides what is gone and what is answered, so a
        #: tick with 4,000 answered requests costs one scan and no per-file stat
        self._answers = set()
        self._present = {}
        #: live writer reserves per folder, number -> file name (rule Q1, Q3)
        self._reserves = {}

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        if self._owns_ledger:
            self._ledger.close()
            self._conn = None

    def _require_open(self, call):
        if self._conn is None:
            raise CommandsRefused(call, ifc.SCHEMA_REFUSED, "the store is closed")

    def _require_governor(self, call):
        if self.role != GOVERNOR_ROLE:
            raise CommandsRefused(
                call, ifc.POLICY_REFUSED,
                f"only the governor role applies a state request; this caller "
                f"is {self.role!r}")

    class _Unit:
        def __init__(self, conn, call):
            self.conn, self.call = conn, call

        def __enter__(self):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise _operational(self.call, exc) from None
            return self.conn

        def __exit__(self, kind, exc, trace):
            if kind is not None:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                return False
            try:
                self.conn.execute("COMMIT")
            except sqlite3.Error as error:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise _operational(self.call, error) from None
            return False

    def _unit(self, call):
        self._require_open(call)
        return self._Unit(self._conn, call)

    # -- the entrance ------------------------------------------------------
    def take(self):
        """One tick: every loop folder's queue from the front, one round each.

        RULE Q (review r6): a spool folder is a queue. Everything unfinished in
        it — a `received` row, a file without a row, a live reserve — is ordered
        by the writer's number and nothing else. The first entry not finished in
        this tick, for any reason, ends that folder's queue for the tick; the
        folders take their front in turns, so a folder of failing requests costs
        one place and never shuts another loop out. The answers are written only
        after the board is published (B4), and a refusal with an answer is
        finished.
        """
        self._require_governor("take")
        answers, named = [], []
        self._scan(named)
        try:
            unaccepted = self._restore(self._conn).get(
                "state") == "unaccepted"
        except CommandsRefused:
            # an unreadable marker stops nothing: every request is refused by
            # name in `_claim`, and the board is still published (r9, c1)
            unaccepted = False
        final = {(row[0], row[1]) for row in self._conn.execute(
            "SELECT sid, request_id FROM spool_requests "
            "WHERE state<>'received'")}
        queues = self._queues(final)
        # answers a failed publish or a kill left out: the missing ones first,
        # from the tick's own listing rather than a stat per request. A correct
        # file is only compared, never rewritten; a wrong one is replaced by the
        # row (P01), and the cap keeps the tick's cost bounded
        missing = [one for one in self.unsettled
                   if one in final and one not in self._answers]
        late = missing[:50]
        if len(late) < 50:      # then a bounded look at files the rows vouch for
            for one in sorted(one for one in self.unsettled
                              if one in final and one in self._answers):
                if len(late) >= 50:
                    break
                late.append(one)
        started = time.monotonic()
        attempted = []
        stuck = set()             # a folder whose front did not finish (Q2)
        position = {sid: 0 for sid in queues}
        while len(attempted) < SETTLE_BATCH:
            if attempted and time.monotonic() - started > TICK_SECONDS:
                break             # the rest stays queued, in its order
            moved = False
            for sid in sorted(queues):
                if sid in stuck or position[sid] >= len(queues[sid]):
                    continue
                entry = queues[sid][position[sid]]
                if entry[0] == "reserve":
                    # a live reserve: its writer is mid-write, so the queue
                    # ends here and nothing behind it is touched (Q2, Q3). It
                    # is not named: a writer at work is not a fault, and only a
                    # crashed reserve (removed in the scan) is named
                    stuck.add(sid)
                    continue
                key = (sid, entry[1])
                attempted.append(key)
                moved = True
                path = self._paths.get(key)
                if path is None:
                    # a `received` row whose file is away: applied from the
                    # row only if the row carried the request; it does not, so
                    # it waits and is named (the way out names the file)
                    position[sid] += 1
                    stuck.add(sid)
                    continue
                try:
                    answer = self._apply_file(sid, entry[1], path, named)
                except CommandsRefused as exc:
                    stuck.add(sid)
                    if exc.code != ifc.LOCK_HELD:
                        named.append({"path": str(path), "why": exc.code})
                    continue
                except Exception as exc:
                    # any exception ends the queue for this tick (Q2)
                    stuck.add(sid)
                    named.append({"path": str(path),
                                  "why": "%s: %s" % (type(exc).__name__, exc)})
                    continue
                if answer is _WAIT:
                    stuck.add(sid)      # unreadable, or its file is away
                    continue
                if answer is None and key in self._held:
                    # a restore is not accepted: the folder waits (Q2), and
                    # every held fact behind it is named once, so the owner sees
                    # all of them (r8, point 4)
                    self._name_held(sid, position[sid] + 1, queues[sid], named)
                    stuck.add(sid)
                    continue
                if answer is not None:
                    answers.append(answer)
                position[sid] += 1      # finished (an answer, or nothing to do)
            if not moved:
                break
        published = True
        try:
            self.publish()
        except Exception as exc:
            published = False
            named.append({"path": str(self.state_root),
                          "why": "the snapshot was not written: %s: %s"
                                 % (type(exc).__name__, exc)})
        if published:
            self._settle_all(named, attempted + late)
        return answers, named

    def _queues(self, final):
        """{sid: [(kind, request_id, name)]} — each folder's queue, in order.

        RULE Q1: everything not finished — a file without a settled row, a
        `received` row, a live reserve — ordered by the writer's number and
        nothing else (not rowid, not held before fresh). A folder whose listing
        failed is left out: nothing is known about it.
        """
        folders = {}
        for sid, request_id in self._paths:
            if (sid, request_id) in final:
                continue
            name = "req-%s.json" % request_id
            folders.setdefault(sid, {})[(self._number(request_id), name)] = (
                "file", request_id, name)
        for sid, request_id in self._held_rows():
            if (sid, request_id) in self._paths:
                continue              # the same entry, seen as its file
            name = "req-%s.json" % request_id
            folders.setdefault(sid, {})[(self._number(request_id), name)] = (
                "row", request_id, name)
        for sid, numbers in self._reserves.items():
            for number, name in numbers.items():
                folders.setdefault(sid, {}).setdefault(
                    (number, name), ("reserve", None, name))
        return {sid: [entries[name] for name in sorted(entries)]
                for sid, entries in folders.items()}

    def _name_held(self, sid, start, entries, named):
        """Name every held fact behind the front once (the restore's queue)."""
        for entry in entries[start:]:
            if entry[0] != "file":
                continue
            key = (sid, entry[1])
            if key in self._held_named:
                continue
            path = self._paths.get(key)
            body = _read_json_file(path) if path is not None else None
            if body is None or body.get("verb") not in self._handlers:
                continue
            self._held_named.add(key)
            self.held.append([sid, entry[1]])
            named.append({"sid": sid, "request_id": entry[1],
                          "why": "held: the store holds a restore that is not "
                                 "accepted; it runs after accept_restored"})

    def _held_rows(self):
        """(sid, request_id) of every row still `received`."""
        try:
            rows = self._conn.execute(
                "SELECT sid, request_id FROM spool_requests "
                "WHERE state='received'").fetchall()
        except sqlite3.Error as exc:
            raise CommandsRefused("take", ifc.SCHEMA_REFUSED,
                                  f"the claimed rows cannot be read: {exc}")                 from None
        return [(row["sid"], row["request_id"]) for row in rows]

    @staticmethod
    def _number(request_id):
        """The writer's number a request id starts with (rule 1)."""
        prefix = str(request_id).split("-", 1)[0]
        if prefix.isdigit():
            return int(prefix)
        digits = "".join(ch for ch in str(request_id) if ch.isdigit())
        return int(digits) if digits else 0

    def _scan(self, named):
        """One listing pass: new files, odd names, case twins (N2, N5, E)."""
        self._new = []
        self._answers = set()
        self._present = {}
        self._unreadable = set()
        self._reserves = {}
        now = time.time()
        if not self.spool_root.is_dir():
            return
        try:
            folders = sorted(self.spool_root.iterdir())
        except OSError as exc:
            named.append({"path": str(self.spool_root),
                          "why": "listing: %s" % exc})
            return
        try:
            known = [row[0] for row in self._conn.execute("SELECT sid FROM "
                                                          "sessions")]
        except sqlite3.Error as exc:
            named.append({"path": "sessions", "why": "listing: %s" % exc})
            known = []
        first = not self._seen
        for folder in folders:
            if not folder.is_dir():
                continue
            if not LANE_SHAPE.match(folder.name):
                named.append({"path": str(folder),
                              "why": "the folder name is not an identifier"})
                continue
            twins = [one for one in known
                     if one.lower() == folder.name.lower()
                     and one != folder.name]
            if twins:
                named.append({"path": str(folder),
                              "why": "the folder name collides in case with "
                                     "the known session %r" % twins[0]})
            try:
                answered = {one.name for one in folder.glob("ans-*.json")}
            except OSError as exc:
                self._unreadable.add(folder.name)
                named.append({"path": str(folder), "why": "listing: %s" % exc})
                continue
            for path in sorted(folder.glob(".reserve-*")):
                part = path.name[len(".reserve-"):]
                if not part.isdigit():
                    continue
                try:
                    when = path.stat().st_mtime
                except OSError:
                    continue
                if abs(now - when) > RESERVE_SECONDS:
                    # a writer that crashed, or a clock in the future: the
                    # number is free again, and the file is named once (Q3).
                    # `now` is older than this listing, so a stamp a moment
                    # ahead is a writer that started meanwhile
                    try:
                        path.unlink()
                    except OSError:
                        continue
                    named.append({"path": str(path),
                                  "why": "a crashed writer's reserve (older "
                                         "than %d s): removed" % RESERVE_SECONDS})
                    continue
                self._reserves.setdefault(folder.name, {})[int(part)] = path.name
            try:
                files = sorted(folder.glob("req-*.json"))
            except OSError as exc:
                self._unreadable.add(folder.name)
                named.append({"path": str(folder), "why": "listing: %s" % exc})
                continue
            self._present[folder.name] = {path.name[len("req-"):-len(".json")]
                                          for path in files}
            self._answers.update((folder.name, name[len("ans-"):-len(".json")])
                                 for name in answered)
            for path in files:
                request_id = path.name[len("req-"):-len(".json")]
                if not LANE_SHAPE.match(request_id):
                    named.append({"path": str(path),
                                  "why": "the file name is not an identifier"})
                    continue
                key = (folder.name, request_id)
                self._paths[key] = path
                if key in self._seen:
                    continue
                self._seen.add(key)
                self.unsettled.add(key)
                if not first:
                    self._new.append(key)
        for key in list(self._paths):
            # the listing decides: a file its folder no longer names is gone (a
            # folder renamed away is gone too), but an unreadable folder says
            # nothing, and its rows keep their place (r10, g1)
            if key[0] in self._unreadable \
                    or key[1] in self._present.get(key[0], ()):
                continue
            self._paths.pop(key, None)
            self._seen.discard(key)

    def _row(self, sid, request_id):
        return self._conn.execute(
            "SELECT * FROM spool_requests WHERE sid=? AND request_id=?",
            (sid, request_id)).fetchone()

    def _apply_file(self, sid, request_id, path, named):
        """One file: a row first, then the answer (A1, A5, B)."""
        row = self._row(sid, request_id)
        if row is not None and row["state"] != "received":
            return                      # final; settle handles the file
        if row is None and self._answered_on_disk(sid, request_id) and \
                self._restore(self._conn).get("state") not in (None, "none"):
            # only a restored store reads it this way: the spool is not in the
            # restore, so an answer file with no row is what the restore undid.
            # The file is named, never applied, and never overwritten.
            named.append({"sid": sid, "request_id": request_id,
                          "why": "an answer file without a row; not applied"})
            self.unsettled.discard((sid, request_id))
            return
        try:
            raw = Path(path).read_bytes()
        except FileNotFoundError:
            # a vanished file without a row leaves the queue; with a row the
            # row is unfinished and the queue waits (Q1, Q2)
            self.unsettled.discard((sid, request_id))
            return _WAIT if row is not None else None
        except OSError as exc:
            misses = self._misses.get((sid, request_id), 0) + 1
            self._misses[(sid, request_id)] = misses
            if misses >= 20:
                named.append({"path": str(path),
                              "why": "not readable after %d ticks: %s"
                                     % (misses, exc)})
            return _WAIT
        self._misses.pop((sid, request_id), None)
        digest = hashlib.sha256(raw).hexdigest()
        try:
            request = state_service.parse_request(raw)
        except ifc.InterfaceRefused as exc:
            # every file that was read gets a row (B3), also not_bound
            return self._record_refusal(sid, request_id, exc.code, digest,
                                        str(exc))
        if (request.sid, request.request_id) != (sid, request_id):
            return self._record_refusal(
                sid, request_id, ifc.REQUEST_NOT_BOUND, digest,
                f"the file says {request.sid}/{request.request_id}")
        answer = self.apply(request, digest=digest)
        if answer is None and (sid, request_id) in self._held:
            if (sid, request_id) not in self._held_named:
                # named once per request, however many ticks it waits
                self._held_named.add((sid, request_id))
                self.held.append([sid, request_id])
            named.append({"sid": sid, "request_id": request_id,
                          "why": "held: the store holds a restore that is not "
                                 "accepted; it runs after accept_restored"})
        return answer

    # -- one request -------------------------------------------------------
    def apply(self, request, digest=None):
        """A request applied once: claim, work outside the lock, record (B)."""
        self._require_governor("apply")
        if digest is None:
            digest = _digest_of(_fields_without_time(request))
        try:
            self._validate(request)
            if request.verb == "next":
                self._check_set_asides()
            revision = self._claim(request, digest)
            if revision is _HELD:
                # a handler verb in a store whose restore is not accepted: the
                # row stays as received, the tick names it, and it runs after
                # the act (r7, point 4)
                self._held.add((request.sid, request.request_id))
                return None
            if revision is None:
                row = self._row(request.sid, request.request_id)
                return self._answer_from(json.loads(row["answer"] or "{}"))
        except CommandsRefused as exc:
            if exc.code == ifc.LOCK_HELD:
                raise
            return self._record_refusal(request.sid, request.request_id,
                                        exc.code, digest, exc.detail, request)
        if request.verb in self._handlers:
            return self._record_handler(request, revision, digest)
        try:
            payload = self._dispatch(request)
            ok, code = True, None
        except CommandsRefused as exc:
            payload, ok, code = {"detail": exc.detail or ""}, False, exc.code
        except ifc.InterfaceRefused as exc:
            payload, ok, code = {"detail": str(exc)}, False, exc.code
        except Exception as exc:
            payload = {"detail": "%s: %s" % (type(exc).__name__, exc)}
            ok, code = False, ifc.REQUEST_INVALID
        if not ok and request.verb == "next":
            for key, value in (("action", None), ("reason", code),
                               ("named", []), ("hold", None),
                               ("blocked", [])):
                payload.setdefault(key, value)
        return self._record(request, revision, payload, ok, code, digest)

    def _validate(self, request):
        if not isinstance(request, ifc.StateRequest):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "not a StateRequest")
        if request.verb not in VERBS and request.verb not in self._handlers:
            raise CommandsRefused(
                "apply", ifc.REQUEST_INVALID,
                f"{request.verb!r} is not one of {VERBS} or of this governor's "
                f"handlers {sorted(self._handlers)}")
        for name in ("request_id", "sid"):
            value = getattr(request, name)
            if not isinstance(value, str) or not value.strip():
                raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                      f"no {name}")
        if request.ticket_key is not None and (
                not isinstance(request.ticket_key, str)
                or not request.ticket_key.strip()):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "a ticket key is text")
        if not isinstance(request.payload, dict):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "the payload is an object")
        for name in ("ticket_key", "resume_hash"):
            value = getattr(request, name)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                      f"{name} is text or None")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                      f"{name} cannot be encoded as UTF-8") \
                    from None
        revision = request.register_revision
        if isinstance(revision, bool) or not isinstance(revision, int) \
                or revision < 0 or revision > 2 ** 63 - 1:
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "the register revision is a whole number a "
                                  "store can hold")

    def _claim(self, request, digest):
        """The row and the revision checks, one short unit (R6, A4)."""
        with self._unit("apply") as conn:
            stored = conn.execute(
                "SELECT * FROM spool_requests WHERE sid=? AND request_id=?",
                (request.sid, request.request_id)).fetchone()
            if stored is not None:
                kept = json.loads(stored["answer"] or "{}")
                if kept.get("request_sha256") not in (None, digest):
                    raise CommandsRefused(
                        "apply", ifc.REQUEST_ID_REUSED,
                        f"{request.request_id} was used by another request")
                if stored["state"] != "received":
                    return None
            handler = request.verb in self._handlers
            try:
                marker = self._restore(conn)
            except CommandsRefused:
                if not handler:
                    raise           # a built-in verb is refused by name, as now
                # a fact is never refused for an unreadable marker: it is held
                # and runs once the marker can be read and its restore, if any,
                # is accepted (r10, h1)
                if stored is None:
                    self._claim_row(conn, request, digest)
                return _HELD
            if marker["state"] == "unaccepted":
                if request.verb not in ALLOWED_UNACCEPTED:
                    if handler:
                        # a handler records facts: hold it, never lose it — and
                        # give it its row, so the arrival order survives a tick
                        # and a restart (r8, point 4)
                        if stored is None:
                            self._claim_row(conn, request, digest)
                        return _HELD
                    # the restored ledger is not the history the outside world
                    # holds until `anchor.accept_restored` records the act
                    raise CommandsRefused(
                        "apply", ifc.POLICY_REFUSED,
                        f"the store holds a restore that has not been accepted "
                        f"({marker.get('drill')}); nothing that depends on the "
                        f"restored ledger is handed out until accept_restored "
                        f"records the act")
            current = self._revision(request.ticket_key)
            if not handler:
                # a handler request records a fact, not a request for work: it
                # is not judged by the register's revision or by a resume hash
                # (r8, point 5). A revision the handler compares itself stays.
                if request.register_revision > current:
                    raise CommandsRefused(
                        "apply", ifc.REQUEST_INVALID,
                        f"the request carries revision "
                        f"{request.register_revision}, newer than the register's "
                        f"{current}")
                if request.register_revision < current:
                    raise CommandsRefused(
                        "apply", ifc.STALE_REVISION,
                        f"the request carries revision "
                        f"{request.register_revision}; the register is at "
                        f"{current}")
                resumed, resumed_at = self._issued_resume(conn, request.sid)
                if resumed is not None and request.resume_hash != resumed:
                    raise CommandsRefused(
                        "apply", ifc.STALE_REVISION,
                        "the request does not carry the resume hash this "
                        "session was issued")
                if (resumed is not None and resumed_at
                        and marker.get("state") not in (None, "none")):
                    issued = self._issued_seq(conn, request.sid)
                    if issued is not None and issued <= int(
                            marker.get("restored_seq") or 0):
                        # a text issued before the restore describes a state the
                        # restore moved; the sequence decides, never a clock (h1).
                        # A store that issues packs without a ledger has no note
                        # to order, and then the hash rule above is the whole
                        # rule.
                        raise CommandsRefused(
                            "apply", ifc.STALE_REVISION,
                            "the resume text was issued before the restore: "
                            "issue a new one (a clock ahead cannot block this)")
            if request.verb == "next":
                unaccounted = self._unaccounted(conn, marker)
                if unaccounted["unaccounted"] or unaccounted["missing"]:
                    # a store with nothing to read owes no reconcile either: the
                    # `reconciles` count was a third condition here and could not
                    # change what a user gets, so it is gone (round 5, mutant 6)
                    raise CommandsRefused(
                        "apply", ifc.POLICY_REFUSED,
                        self._restore_reason(unaccounted))
            if stored is None:
                self._claim_row(conn, request, digest)
            return current

    def _claim_row(self, conn, request, digest):
        """The row of a claimed request: received, with its arrival time."""
        conn.execute(
            "INSERT INTO spool_requests(request_id, sid, verb, "
            "register_revision, ticket_key, resume_hash, received_at, "
            "state, answer) VALUES(?, ?, ?, ?, ?, ?, ?, 'received', ?)",
            (request.request_id, request.sid, request.verb,
             request.register_revision, request.ticket_key,
             request.resume_hash, _utc(self._clock()),
             json.dumps(dict({"request_sha256": digest},
                             **_answer_identity(request)))))

    def _unaccounted(self, conn, marker):
        """What a restore still holds back, between the reconciles (R11).

        Without a restore nothing is held: a drift finding is reported by
        `reconcile` and gates nothing. With one, `next` needs a reconcile since
        it that has read every live ticket and every intent target, beside the
        acceptance, and every key another one found settled by a row.
        """
        if marker.get("state") in (None, "none"):
            return {"reconciles": 0, "read": [], "found": [],
                    "unaccounted": [], "missing": []}
        try:
            prior = resume.since_restore(conn, marker.get("restored_seq") or 0)
            settled = resume.set_aside(conn)
        except resume.ResumeRefused as exc:
            raise CommandsRefused(
                "apply", exc.code,
                f"the reconciles since the restore cannot be read: "
                f"{exc.detail or ''}") from None
        unaccounted = [one for one in prior["found"] if one.get("key") and
                       int(settled.get(one["key"], -1)) <
                       int(one.get("seq") or 0) and
                       conn.execute("SELECT 1 FROM remote_write_intents WHERE "
                                    "key=?", (one["key"],)).fetchone() is None]
        missing = [one for one in self._required_reads(conn, marker)
                   if one not in prior["read"]]
        return dict(prior, unaccounted=unaccounted, missing=missing)

    @staticmethod
    def _restore_reason(state):
        """The refusal's words: what is missing, and the act that settles it."""
        parts = []
        if state["unaccounted"]:
            keys = [str(one["key"]) for one in state["unaccounted"]]
            parts.append(
                "the remote holds %s this store has no intent for (%s): "
                "adopt(<key>, <ticket>, actor, reason) settles one, and "
                "set_aside(<key>, actor, reason, witness=<ticket>) settles one "
                "the tracker no longer holds. Two objects with one key have no "
                "act: delete all but one on the tracker, then reconcile. An "
                "object whose content hash the adapter does not report has no "
                "act either: the adapter must deliver body_hash, then reconcile"
                % ("an object" if len(keys) == 1 else "objects",
                   ", ".join(keys[:3])))
        if state["missing"]:
            parts.append("not read since the restore: %s; ask reconcile for "
                         "them, or set_aside(<ticket>, actor, reason, "
                         "witness=<ticket>) when the tracker answers for no "
                         "read of it. A listing that came back empty over a "
                         "comment this store wrote is a deletion, not a read: "
                         "set_aside(<key>, actor, reason, witness=<ticket>) "
                         "settles it, then reconcile" % ", ".join(
                             state["missing"][:3]))
        if not state["reconciles"]:
            parts.append("no reconcile has run since the restore; ask for one "
                         "(it needs a tracker adapter: without one nothing is "
                         "read)")
        parts.append(NOT_CHECKED_TEXT)
        return "; ".join(parts) + "; no action is handed out until then"

    def _check_set_asides(self):
        """`next` checks again: an act for a ticket that answers now is spent.

        A set-aside says the tracker no longer answers for a ticket. If it does
        answer now, the act vouches for nothing until a reconcile has read that
        ticket since the restore (r6, point 3). One listing per act, and only for
        tickets (a key is settled by what a reconcile found, not by a read).
        """
        if self._writer is None or self._adapter is None:
            return
        try:
            marker = self._restore(self._conn)
            acts = resume.set_aside(self._conn)
        except resume.ResumeRefused as exc:
            raise CommandsRefused(
                "apply", exc.code,
                f"the set-aside acts cannot be read: {exc.detail or ''}") \
                from None
        if not acts:
            return
        try:
            read = resume.since_restore(self._conn,
                                        marker.get("restored_seq") or 0)["read"]
        except resume.ResumeRefused as exc:
            raise CommandsRefused(
                "apply", exc.code,
                f"the reconciles since the restore cannot be read: "
                f"{exc.detail or ''}") from None
        for what in acts:
            if what.startswith(remote_writes.KEY_PREFIX) or any(
                    remote_writes._same_ticket(what, one) for one in read):
                continue
            try:
                findings = self._writer.drift(self._adapter, what)
            except Exception:
                continue          # cannot tell: the restore gate still holds
            # an empty listing is an answer (the tracker spoke), and so is a
            # restored object the tracker says is gone; only what is **no
            # answer** — a listing that failed, an identity that could not be
            # read — leaves the act as it was, named, and never holds it for
            # ever (LED-4#0, r24)
            if findings and all(getattr(one, "kind", "") in
                                remote_writes.NOT_AN_ANSWER
                                for one in findings):
                continue
            raise CommandsRefused(
                "apply", ifc.POLICY_REFUSED,
                f"{what} was set aside as gone and the tracker answers for it "
                f"now: the act is spent, so ask reconcile for it before work is "
                f"handed out")

    def _finish(self, request, answer, digest, event=None):
        """The one writer of final rows (B5): a final row is changed by nobody."""
        sid, request_id = request.sid, request.request_id
        for _attempt in range(2):
            with self._unit("apply") as conn:
                row = conn.execute(
                    "SELECT state, answer FROM spool_requests WHERE sid=? "
                    "AND request_id=?", (sid, request_id)).fetchone()
                if row is not None and row["state"] != "received":
                    self.unsettled.add((sid, request_id))
                    return self._answer_from(json.loads(row["answer"]))
                if row is None:
                    revision = getattr(request, "register_revision", 0)
                    if isinstance(revision, bool) or not isinstance(
                            revision, int) or not 0 <= revision <= 2 ** 63 - 1:
                        revision = 0      # a value no store can hold
                    conn.execute(
                        "INSERT INTO spool_requests(request_id, sid, verb, "
                        "register_revision, ticket_key, resume_hash, "
                        "received_at, state, answer) VALUES(?, ?, ?, ?, ?, ?, "
                        "?, 'received', ?)",
                        (request_id, sid,
                         str(getattr(request, "verb", "next") or "next"),
                         revision, getattr(request, "ticket_key", None),
                         getattr(request, "resume_hash", None),
                         _utc(self._clock()),
                         json.dumps({"request_sha256": digest})))
                if event is not None:
                    try:
                        self._event(conn, request, event[0], event[1])
                    except ifc.InterfaceRefused as exc:
                        if exc.code != ifc.DUPLICATE_EVENT:
                            raise CommandsRefused("apply", exc.code,
                                                  str(exc)) from None
                        continue        # another governor: read its row
                body = dict(state_service.answer_body(answer))
                body["request_sha256"] = digest
                changed = conn.execute(
                    "UPDATE spool_requests SET state=?, answer=? WHERE sid=? "
                    "AND request_id=? AND state='received'",
                    ("answered" if answer.ok else "refused",
                     json.dumps(body, sort_keys=True), sid, request_id))
                if changed.rowcount != 1:
                    raise CommandsRefused("apply", ifc.SCHEMA_REFUSED,
                                          "the row moved under the record")
            self.unsettled.add((sid, request_id))
            return answer
        raise CommandsRefused("apply", ifc.REQUEST_ID_REUSED,
                              "another governor recorded this request")

    def _record(self, request, revision, payload, ok, code, digest):
        answer = self._answer(request, ok=ok, code=code, payload=payload,
                              revision=revision)
        return self._finish(request, answer, digest, event=(payload, ok))

    def _record_handler(self, request, revision, digest):
        """One handler request: its rows, its event and its answer, one unit.

        The handler runs under a savepoint inside this unit, so a refusal it
        raises undoes its rows and still leaves the refused answer row and its
        refusal event — the request is settled either way, never retried forever.
        """
        handler = self._handlers[request.verb]
        sid, request_id = request.sid, request.request_id
        with self._unit("apply") as conn:
            row = conn.execute(
                "SELECT state, answer FROM spool_requests WHERE sid=? AND "
                "request_id=?", (sid, request_id)).fetchone()
            if row is not None and row["state"] != "received":
                return self._answer_from(json.loads(row["answer"] or "{}"))
            if row is None:
                conn.execute(
                    "INSERT INTO spool_requests(request_id, sid, verb, "
                    "register_revision, ticket_key, resume_hash, received_at, "
                    "state, answer) VALUES(?, ?, ?, ?, ?, ?, ?, 'received', ?)",
                    (request_id, sid, request.verb, revision,
                     request.ticket_key, request.resume_hash,
                     _utc(self._clock()),
                     json.dumps(dict({"request_sha256": digest},
                                     **_answer_identity(request)))))
            ok, code, payload = True, None, {}
            try:
                with self._ledger.unit(conn):     # the handler's savepoint
                    payload = handler(conn, self._ledger, request) or {}
            except ifc.InterfaceRefused as exc:
                # only a locked, busy, full or I/O store is tried again; the
                # unit is rolled back, no answer is written, and the next tick
                # repeats it. Everything else is the final answer its text names.
                if _repeatable(exc):
                    raise CommandsRefused("apply", exc.code, str(exc)) from None
                payload, ok, code = ({"detail": exc.detail or str(exc)},
                                     False, exc.code)
            except (sqlite3.Error, OSError, MemoryError) as exc:
                # a raw store error the ledger did not translate: same rule
                if _repeatable(exc):
                    raise CommandsRefused(
                        "apply", ifc.LOCK_HELD,
                        "%s: %s" % (type(exc).__name__, exc)) from None
                payload = {"detail": "%s: %s" % (type(exc).__name__, exc)}
                ok, code = False, ifc.REQUEST_INVALID
            except Exception as exc:
                # a programming error is final, and it names its type
                payload = {"detail": "%s: %s" % (type(exc).__name__, exc)}
                ok, code = False, ifc.REQUEST_INVALID
            try:
                self._event(conn, request, payload, ok)
            except ifc.InterfaceRefused as exc:
                if exc.code != ifc.DUPLICATE_EVENT:
                    raise CommandsRefused("apply", exc.code, str(exc)) from None
            answer = self._answer(request, ok=ok, code=code, payload=payload,
                                  revision=revision)
            changed = conn.execute(
                "UPDATE spool_requests SET state=?, answer=? WHERE sid=? AND "
                "request_id=? AND state='received'",
                ("answered" if ok else "refused",
                 json.dumps(dict(state_service.answer_body(answer),
                                 request_sha256=digest,
                                 **_answer_identity(request)), sort_keys=True),
                 sid, request_id))
            if changed.rowcount != 1:
                raise CommandsRefused("apply", ifc.SCHEMA_REFUSED,
                                      "the row moved under the record")
        self.unsettled.add((sid, request_id))
        return answer

    def _record_refusal(self, sid, request_id, code, digest, detail,
                        request=None):
        """A row for a file that could not be applied (A1, B3); no file."""
        if request is None:
            request = ifc.StateRequest(request_id=request_id, sid=sid,
                                       verb="next", register_revision=0,
                                       payload={}, requested_at="")
        request = dataclasses.replace(
            request, verb=_storable(request.verb) or "next",
            ticket_key=_storable(request.ticket_key),
            resume_hash=_storable(request.resume_hash))
        answer = self._answer(request, ok=False, code=code,
                              payload={"detail": detail or "", "sid": sid})
        return self._finish(request, answer, digest)

    # -- the one answer writer ---------------------------------------------
    def settle(self, sid, request_id):
        """Make the answer file equal to the final row; the only writer (A2)."""
        if not (self.spool_root / str(sid)
                / ("req-%s.json" % request_id)).is_file():
            # the request file is gone: nothing is written, no folder is made
            self.unsettled.discard((sid, request_id))
            return True
        row = self._row(sid, request_id)        # an sqlite error raises (B7)
        if row is None or row["state"] == "received":
            return False
        try:
            answer = self._answer_from(json.loads(row["answer"] or "{}"))
        except (TypeError, ValueError) as exc:
            raise CommandsRefused("settle", ifc.REQUEST_INVALID,
                                  f"the stored answer of {request_id} cannot "
                                  f"be read: {exc}") from None
        if not isinstance(answer.request_id, str) or not answer.request_id:
            raise CommandsRefused("settle", ifc.REQUEST_INVALID,
                                  f"the stored answer of {request_id} names "
                                  f"no request")
        if not LANE_SHAPE.match(str(sid)) or not LANE_SHAPE.match(
                str(request_id)):
            return False
        path = self.spool_root / str(sid) / ("ans-%s.json" % request_id)
        try:
            if path.is_file() and self._same_file(path, answer):
                return True
            body = state_service.answer_body(answer)
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(prefix=".ans-",
                                                 dir=str(path.parent))
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    json.dump(body, stream, indent=2, sort_keys=True)
                os.replace(temporary, str(path))
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
            return True
        except Exception:
            raise           # a failed write is named and the id stays (B7)

    def _answered_on_disk(self, sid, request_id):
        """An answer file exists for this id, with no row to vouch for it."""
        if not LANE_SHAPE.match(str(sid)) or not LANE_SHAPE.match(
                str(request_id)):
            return False
        try:
            return (self.spool_root / str(sid)
                    / ("ans-%s.json" % request_id)).is_file()
        except OSError:
            return False

    @staticmethod
    def _same_file(path, answer):
        try:
            kept = Path(path).read_text(encoding="utf-8")
            body = json.dumps(state_service.answer_body(answer), indent=2,
                              sort_keys=True)
        except (OSError, ValueError):
            return False
        return kept.strip() == body.strip()

    def _settle_all(self, named, order):
        """Settle what this tick applied, one item at a time (A3, point 1).

        A request that was held and has now run is settled like any other: it is
        the answer file the sender waits for (r9, a1). Its place in the order is
        the queue's (rule Q, one round each), so nothing re-orders it.
        """
        for sid, request_id in order:
            try:
                row = self._row(sid, request_id)
                file_gone = not (self.spool_root / str(sid)
                                 / ("req-%s.json" % request_id)).is_file()
                if row is not None and row["state"] == "received" \
                        and file_gone:
                    # the file may be away for a tick (a drive not mounted, a
                    # synced folder caught mid-sync): the row stays received
                    # and runs when it is back, and it is named once (r10, g1)
                    self.unsettled.discard((sid, request_id))
                    if (sid, request_id) not in self._gone_named:
                        self._gone_named.add((sid, request_id))
                        named.append({"sid": sid, "request_id": request_id,
                                      "why": "claimed, but the request file is "
                                             "gone: it stays received and runs "
                                             "when the file is back"})
                    continue
                if (sid, request_id) in self.unsettled:   # to the back
                    self.unsettled.discard((sid, request_id))
                    self.unsettled.add((sid, request_id))
                if self.settle(sid, request_id):
                    self.unsettled.discard((sid, request_id))
            except Exception as exc:
                named.append({"path": "%s/%s" % (sid, request_id),
                              "why": "%s: %s" % (type(exc).__name__, exc)})

    def _answer(self, request, *, ok, code, payload, revision=None):
        body = dict(payload or {})
        # `own` is the event's own view of one reconcile; the answer carries the
        # aggregate only, and the internal key never leaves (r6, point 5)
        body.pop("own", None)
        body["sid"] = request.sid
        return ifc.StateAnswer(
            request_id=request.request_id, ok=ok, code=code, payload=body,
            answered_at=_utc(self._clock()),
            register_revision=(self._revision(request.ticket_key)
                               if revision is None else revision))

    @staticmethod
    def _answer_from(body):
        return ifc.StateAnswer(
            request_id=body.get("request_id"), ok=bool(body.get("ok")),
            code=body.get("code"), payload=body.get("payload") or {},
            answered_at=body.get("answered_at") or "",
            register_revision=body.get("register_revision"))

    def _event(self, conn, request, payload, ok):
        entity = f"{request.sid}/{request.request_id}"
        body = {k: payload.get(k) for k in
                ("intents", "deviations", "found", "read", "action", "reason",
                 "complete") if k in payload}
        if isinstance(payload.get("own"), dict):
            # this request's own view only: the aggregate is derived from the
            # events by `resume.since_restore`, nowhere else (R11)
            for name in ("read", "found", "deviations"):
                body[name] = payload["own"].get(name) or []
        event = ifc.Event(
            event_id="spool-" + hashlib.sha256(
                (entity + ":" + request.verb).encode("utf-8")).hexdigest()[:24],
            kind="decision" if ok else "refusal", entity_type="spool_request",
            entity_id=entity, at=_utc(self._clock()), actor=self.actor,
            actor_role=self.role, ticket_key=request.ticket_key,
            register_revision=request.register_revision,
            payload={"verb": request.verb, "ok": ok, "answer": body})
        self._ledger.append(conn, event,
                            self._ledger.current_revision(
                                conn, "spool_request", entity))

    def _revision(self, ticket_key):
        if self._register is None:
            return 0
        return int(self._register.revision(ticket_key))

    def _restore(self, conn):
        """The restore marker, or a refusal: a marker that cannot be read is
        not "never restored" (fail closed)."""
        try:
            return resume.restore_state(conn)
        except Exception as exc:
            code = getattr(exc, "code", None)
            raise CommandsRefused(
                "apply", code if code in ifc.CODES else ifc.SCHEMA_REFUSED,
                f"the restore marker cannot be read: {type(exc).__name__}: {exc}"
            ) from None

    def _issued_resume(self, conn, sid):
        row = conn.execute("SELECT resume_issued_hash, resume_issued_at FROM "
                           "sessions WHERE sid=?", (sid,)).fetchone()
        if row is None:
            return None, None
        return row["resume_issued_hash"], row["resume_issued_at"]

    def _issued_seq(self, conn, sid):
        """The ledger sequence of this session's last pack issuance, or None."""
        row = conn.execute(
            "SELECT MAX(seq) FROM events WHERE entity_type='session' AND "
            "json_extract(payload, '$.action')='resume' AND "
            "entity_id=?", (str(sid),)).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else None

    # -- the verbs ---------------------------------------------------------
    def _dispatch(self, request):
        if request.verb in self._handlers:
            return self._run_handler(request)
        if request.verb == "init":
            return self._init(request)
        if request.verb == "reconcile":
            return self._reconcile(request)
        return self._next(request)

    def _run_handler(self, request):
        """A handler verb records facts; its answer is a mapping or a refusal."""
        handler = self._handlers[request.verb]
        if not callable(handler):
            raise CommandsRefused(request.verb, ifc.REQUEST_INVALID,
                                  f"the handler for {request.verb!r} is not "
                                  f"callable")
        try:
            answer = handler(self._conn, self._ledger, request)
        except CommandsRefused:
            raise
        except ifc.InterfaceRefused as exc:
            raise CommandsRefused(request.verb, exc.code, str(exc)) from None
        except Exception as exc:
            raise CommandsRefused(request.verb, ifc.REQUEST_INVALID,
                                  f"{type(exc).__name__}: {exc}") from None
        if not isinstance(answer, dict):
            raise CommandsRefused(request.verb, ifc.REQUEST_INVALID,
                                  "a handler answers with a mapping")
        return answer

    def _init(self, request):
        """The onboarding answer; the caller holds `state_service.init_lock`.

        `ops.init` takes the governor's mutex before the store is created and
        keeps it around this call, so the exclusion is the caller's and is not
        taken twice (Y-7).
        """
        holder = f"{self.actor}:{request.sid}:{request.request_id}"
        before = state_service.read_snapshot(self.state_root)
        return {"initialized": True, "holder": holder,
                "store": str(self.db_path),
                "checked": {"snapshot_reason": before.reason,
                            "snapshot_stale": before.stale,
                            "snapshot_tick": before.tick}}

    def _reconcile(self, request):
        """Phase (b) of a reconcile: no transaction is open here (R6)."""
        payload = {"intents": [], "leases": _part(), "deviations": [],
                   "found": [], "read": [], "missing": [], "unaccounted": [],
                   "settled": True, "complete": False}
        open_intents = self._conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents WHERE state IN "
            "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')").fetchone()[0]
        if self._writer is None or self._adapter is None:
            payload["intents"] = _part()          # not_given (N6b)
            payload["settled"] = not open_intents
        else:
            try:
                outcomes = self._writer.reconcile(self._adapter)
            except Exception as exc:
                payload["intents"] = _part(unreadable=ifc.ADAPTER_UNKNOWN)
                payload["settled"] = False
                payload["detail"] = f"{type(exc).__name__}: {exc}"
                outcomes = []
            for outcome in outcomes:
                payload["intents"].append({
                    "key": outcome.intent.key, "state": outcome.intent.state,
                    "why": outcome.why})
                if outcome.intent.state in OPEN_STATES:
                    payload["settled"] = False
        if self._leases is not None:
            try:
                held = self._leases.held()
            except Exception as exc:
                payload["leases"] = _part(
                    unreadable=getattr(exc, "code", None)
                    or ifc.SCHEMA_REFUSED)
            else:
                payload["leases"] = _part(True, value=[
                    {"lease_id": one.lease_id, "kind": one.kind,
                     "scope": one.scope, "ends_at": one.ends_at}
                    for one in held])
        else:
            payload["leases"] = _part()
        for key in (request.payload or {}).get("tickets") or ():
            payload["deviations"].extend(self._deviations(key))
            read_ok, findings = self._drift(key)
            payload["found"].extend(findings)
            if read_ok:
                payload["read"].append(str(key))
        # the event carries what THIS request read, found and missed; the answer
        # and the board carry the aggregate, and there is one aggregation only:
        # `resume.since_restore`
        own = {"read": list(payload["read"]), "found": list(payload["found"]),
               "deviations": list(payload["deviations"])}
        reading = self._restore_reading(payload["read"], payload["found"])
        payload.update(reading)
        payload["own"] = own
        asked = [str(one) for one in (request.payload or {}).get("tickets") or ()]
        unread_asked = [one for one in asked if one not in own["read"]]
        tracker_failed = any("unreadable" in str(one.get("tracker"))
                             for one in payload["deviations"])
        payload["complete"] = (bool(payload["settled"])
                               and self._writer is not None
                               and self._adapter is not None
                               and not tracker_failed
                               and not payload["missing"]
                               and not unread_asked
                               and not payload["unaccounted"])
        return payload

    def _restore_reading(self, read, found):
        """What the reconciles since the restore between them have settled (R11).

        The findings add up and the reads add up: a later reconcile that asks
        about no ticket cannot make an earlier read, an earlier object or an
        earlier failed listing disappear. A key leaves only when the store holds
        an intent row for it — an `adopt`, or a write of its own.
        """
        marker = self._restore(self._conn)
        if marker.get("state") in (None, "none"):
            return {"read": list(read), "found": list(found),
                    "unaccounted": [], "missing": [], "reconciles": 0}
        try:
            prior = resume.since_restore(self._conn,
                                         marker.get("restored_seq") or 0)
        except resume.ResumeRefused as exc:
            raise CommandsRefused("reconcile", exc.code,
                                  f"the reconciles cannot be read: "
                                  f"{exc.detail or ''}") from None
        merged_read = list(prior["read"])
        for one in read:
            if str(one) not in merged_read:
                merged_read.append(str(one))
        merged = list(prior["found"])
        seen = [(one.get("key"), one.get("why"), one.get("ticket"))
                for one in merged]
        for one in found:
            seen_key = (one.get("key"), one.get("why"), one.get("ticket"))
            if seen_key not in seen:
                merged.append(one)
                seen.append(seen_key)
            else:
                # this request saw it now, so its own reading is the later one
                merged[seen.index(seen_key)] = one
        settled = resume.set_aside(self._conn)
        unaccounted = [one for one in merged if one.get("key") and
                       (one.get("seq") is None or
                        int(settled.get(one["key"], -1)) < int(one["seq"])) and
                       self._conn.execute("SELECT 1 FROM remote_write_intents "
                                          "WHERE key=?",
                                          (one["key"],)).fetchone() is None]
        missing = [one for one in self._required_reads(self._conn, marker)
                   if one not in merged_read]
        return {"read": merged_read, "found": merged,
                "unaccounted": unaccounted, "missing": missing,
                "reconciles": prior["reconciles"]}

    def _required_reads(self, conn, marker):
        """The tickets a reconcile since a restore has to have read (R11).

        Only what a listing can see: a live ticket the store knew **before** the
        restore (by ledger sequence), the target of a **comment-kind** intent
        still open, and the target of a comment intent that was **confirmed**
        before the restore — the object may have been deleted since, and only
        the listing can say. Push, PR, status and label objects are not listed by
        `read_comments`, so they are named as not checked and block nothing.
        """
        cut = int(marker.get("restored_seq") or 0)
        out = []
        for row in conn.execute(
                "SELECT DISTINCT entity_id FROM events WHERE "
                "entity_type='ticket' AND seq < ? ORDER BY entity_id",
                (cut,)):
            state = self._ledger.current_state(conn, "ticket", row[0])
            if state not in (None, "DONE") and str(row[0]) not in out:
                out.append(str(row[0]))
        for row in conn.execute(
                "SELECT DISTINCT target FROM remote_write_intents WHERE "
                "kind='comment' AND state IN ('INTENDED', 'WRITTEN', "
                "'OUTCOME_UNKNOWN') ORDER BY target"):
            if row[0] is not None and str(row[0]) not in out \
                    and self._ledger.current_state(
                        conn, "ticket", str(row[0])) != "DONE":
                out.append(str(row[0]))
        for row in conn.execute(
                "SELECT DISTINCT i.target FROM remote_write_intents i "
                "WHERE i.kind='comment' AND i.state='CONFIRMED' AND NOT EXISTS "
                "(SELECT 1 FROM events e WHERE e.entity_type='remote_write' "
                "AND e.entity_id=i.intent_id AND e.seq > ?) ORDER BY i.target",
                (cut,)):
            if row[0] is not None and str(row[0]) not in out \
                    and self._ledger.current_state(
                        conn, "ticket", str(row[0])) != "DONE":
                out.append(str(row[0]))
        for one in resume.set_aside(conn):
            if one in out:
                out.remove(one)
        return out

    def _drift(self, ticket_key):
        """(read, findings): objects here that this store has no intent row for.

        One remote object, one key: a restore can remove the intent row of a
        write that landed, and then the key is the only thing that finds it
        again. A listing that failed — or an empty one over a written row — is
        not a read, and the ticket is then neither read nor complete (D).
        """
        if self._writer is None or self._adapter is None:
            return False, []
        try:
            findings = self._writer.drift(self._adapter, ticket_key)
        except Exception as exc:
            return False, [{"key": "", "ticket": str(ticket_key),
                            "remote_id": "", "why": "unreadable",
                            "detail": f"{type(exc).__name__}: {exc}"}]
        out = []
        unread = False
        for one in findings:
            kind = getattr(one, "kind", "") or ""
            if kind in remote_writes.LISTING_UNREAD:
                unread = True
            entry = {"key": getattr(one, "key", "") or "",
                     "ticket": str(ticket_key),
                     "remote_id": getattr(one, "remote_id", "") or "",
                     "why": kind,
                     "detail": getattr(one, "why", "") or ""}
            if kind == remote_writes.OWNER_ACCOUNT_SHARED:
                # a fact about the login, not about this ticket (LED-4#0 r24):
                # one state per request, however many tickets it names
                entry["ticket"] = ""
            if entry not in out:
                out.append(entry)
        return not unread, out

    def _deviations(self, ticket_key):
        if not isinstance(ticket_key, str):
            return [{"ticket": str(ticket_key), "why": "not a ticket key"}]
        ledger_state = self._ledger.current_state(self._conn, "ticket",
                                                  ticket_key)
        if self._tracker is None:
            return [{"ticket": ticket_key, "ledger": ledger_state,
                     "tracker": "not_given"}]
        try:
            view = self._tracker.read_ticket(ticket_key)
        except Exception as exc:
            return [{"ticket": ticket_key, "ledger": ledger_state,
                     "tracker": f"unreadable: {type(exc).__name__}"}]
        if ledger_state is not None:
            # r25 (2): the ledger holds the harness state ("DONE"), read_ticket
            # answers the platform's word ("Done"); the comparison asks the
            # adapter's one translator, which the gate forwards.
            reader = getattr(self._tracker, "platform_word", None)
            word = ledger_state
            if callable(reader):
                try:
                    word = reader(ledger_state)
                except Exception:          # noqa: BLE001 - the word as it came
                    word = ledger_state
            if view.state != word:
                return [{"ticket": ticket_key, "ledger": ledger_state,
                         "tracker": view.state}]
        return []

    # -- next --------------------------------------------------------------
    def _next(self, request):
        """One legal action from the ledger, or a named reason (R4, N4)."""
        holds_part, active_holds = self._read_holds()
        incidents_part, open_rows = self._read_incidents()
        lane, why = self._session_lane(request.sid)
        if lane is None:
            raise CommandsRefused("next", ifc.POLICY_REFUSED, why)
        asked_lane = (request.payload or {}).get("lane")
        if asked_lane not in (None, "") and asked_lane != lane:
            raise CommandsRefused(
                "next", ifc.POLICY_REFUSED,
                f"the request names the lane {asked_lane!r}; this session is "
                f"{lane!r}")
        asks = (request.payload or {}).get("tickets") or ()
        if not isinstance(asks, (list, tuple)):
            raise CommandsRefused("next", ifc.REQUEST_INVALID,
                                  "tickets is a list of keys")
        answered_tickets = [one for one, in
                            self._conn.execute(
                                "SELECT DISTINCT entity_id FROM events WHERE "
                                "entity_type='ticket'")]
        parts = {"holds": holds_part, "incidents": incidents_part}
        if holds_part["state"] != "read" or incidents_part["state"] != "read":
            reason = ("holds_" + holds_part["state"]
                      if holds_part["state"] != "read"
                      else "incidents_" + incidents_part["state"])
            return {"action": None, "reason": reason, "gated": True,
                    "hold": None, "tickets": list(asks), "named": [],
                    "blocked": [], "parts": parts}
        unknown_holds = self._unknown_hold_scopes(active_holds,
                                                  answered_tickets, lane)
        named, chosen = [], None
        gating = None
        leases_part, held = self._held_leases()
        for ticket in asks:
            if not isinstance(ticket, str) or not ticket.strip():
                named.append({"ticket": str(ticket), "why": "not a ticket key"})
                continue
            state = self._ledger.current_state(self._conn, "ticket", ticket)
            if state is None:
                named.append({"ticket": ticket,
                              "why": "no ticket in the ledger"})
                continue
            action = ACTION_OF.get(state)
            if action is None:
                named.append({"ticket": ticket, "why": f"the ticket is {state}"})
                continue
            blocker = self._other_session_lease(ticket, request.sid, lane,
                                                leases_part, held)
            if blocker is not None:
                named.append({"ticket": ticket, "why": blocker})
                continue
            hold_id = self._gating_hold(ticket, lane, action, holds_part,
                                        active_holds)
            if hold_id is not None:
                gating = gating or hold_id
                named.append({"ticket": ticket,
                              "why": f"gated_by_hold:{hold_id}"})
                continue
            blocked = self._lane_blocked(lane, incidents_part, open_rows,
                                         ticket)
            if blocked is not None:
                named.append({"ticket": ticket, "why": blocked})
                continue
            custody = self._custody(lane, ticket, incidents_part, open_rows)
            if custody is not None:
                named.append({"ticket": ticket, "why": custody})
                continue
            chosen = {"ticket": ticket, "lane": lane, "state": state,
                      "action": action, "gated": False}
            break
        if chosen is not None:
            return {"action": chosen, "reason": None, "gated": False,
                    "hold": None, "tickets": list(asks), "named": named,
                    "hold_scope_unknown": unknown_holds, "blocked": [],
                    "parts": dict(parts, leases=leases_part)}
        reason = "nothing_to_do"
        hold_id = None
        if gating is not None:
            hold_id = gating
        return {"action": None, "reason": reason, "gated": True,
                "hold": hold_id, "tickets": list(asks), "named": named,
                "hold_scope_unknown": unknown_holds,
                "blocked": [one for one in named
                            if "lane_blocked" in str(one.get("why"))],
                "parts": dict(parts, leases=leases_part)}

    # -- public names for the readers (S9 OPS-1) ---------------------------
    def init(self, request):
        """`_init` under its public name; ops and the spool call the same body."""
        return self._init(request)

    def reconcile(self, request):
        """`_reconcile` under its public name; one reconcile, two callers."""
        return self._reconcile(request)

    def next_action(self, request):
        """`_next` under its public name; no second decision table."""
        return self._next(request)

    def _session_lane(self, sid):
        """The lane as the stores spell it: "<sprint>/<lane>" (N1)."""
        row = self._conn.execute("SELECT lane, sprint FROM sessions WHERE "
                                 "sid=?", (sid,)).fetchone()
        if row is None:
            return None, f"session {sid!r} is not imported"
        if not row["lane"]:
            return None, f"session {sid!r} names no lane"
        lane = row["lane"]
        if row["sprint"] and not lane.startswith(row["sprint"] + "/"):
            lane = f"{row['sprint']}/{lane}"
        return lane, None

    @staticmethod
    def _norm(text):
        """One spelling for a scope or a lane: lower case, no trailing slash."""
        return str(text or "").strip().rstrip("/").casefold()

    @classmethod
    def _scope_covers(cls, scope, lane, ticket, action):
        """A hold on a lane covers its children; one on a sprint covers it."""
        text = cls._norm(scope)
        if not text:
            return False
        if text in (cls._norm(ticket), cls._norm(action)):
            return True
        if not lane:
            return False
        name = cls._norm(lane)
        return name == text or name.startswith(text + "/")

    def _read_holds(self):
        if self._register is None:
            return _part(), []
        try:
            active = [one for one in self._register.holds()
                      if getattr(one, "state", None) in ("held", "active",
                                                         "pending")]
        except Exception as exc:
            return _part(unreadable=getattr(exc, "code", None)
                         or ifc.SCHEMA_REFUSED), []
        return _part(True, value=[{"hold_id": one.hold_id, "scope": one.scope,
                                   "state": one.state} for one in active]), \
            active

    def _read_incidents(self):
        """In the store on this connection; the JSON file is no fallback (R5)."""
        try:
            rows = incidents_store.open_incidents(self._conn)
        except Exception as exc:
            return _part(unreadable=getattr(exc, "code", None)
                         or ifc.INCIDENTS_UNMIGRATED), []
        return _part(True, value=[{"id": row["id"], "lane": row["lane"]}
                                  for row in rows]), rows

    def _held_leases(self):
        if self._leases is None:
            return _part(), []
        try:
            return _part(True, value=[one.lease_id for one in
                                      self._leases.held()]), \
                list(self._leases.held())
        except Exception as exc:
            return _part(unreadable=getattr(exc, "code", None)
                         or ifc.SCHEMA_REFUSED), []

    @staticmethod
    def _own_lease(owner_id, sid, lane):
        return owner_id in (sid, lane) or (
            lane and str(owner_id).startswith(lane + "/"))

    def _other_session_lease(self, ticket, sid, lane, leases_part, held):
        """A lease on the ticket is held until the store releases it (S1)."""
        if leases_part["state"] == "not_given":
            return None
        if leases_part["state"] == "unreadable":
            return "leases_unreadable"
        for lease in held:
            if lease.scope != ticket:
                continue
            if lease.state != "held":
                continue
            if self._own_lease(lease.owner_id, sid, lane):
                continue
            return f"leased_by:{lease.owner_id}"
        return None

    def _gating_hold(self, ticket, lane, action, holds_part, active_holds):
        if holds_part["state"] != "read":
            return None
        for one in active_holds:
            if self._scope_covers(one.scope, lane, ticket, action):
                return one.hold_id
        return None

    def _unknown_hold_scopes(self, active_holds, tickets, lane):
        """A hold on nothing the harness can name gates nothing, and says so."""
        lanes = []
        for row in self._conn.execute(
                "SELECT sprint, lane FROM sessions WHERE lane IS NOT NULL "
                "AND parent_sid IS NULL"):
            sprint, name = str(row[0] or ""), str(row[1] or "")
            lanes.append((sprint + "/" + name) if sprint else name)
        known = {self._norm(one) for one in list(tickets) + list(ACTIONS)
                 + lanes}
        known |= {self._norm(one.split("/")[0]) for one in lanes}
        if lane:
            known.add(self._norm(lane))
        unknown = []
        for one in active_holds:
            text = self._norm(getattr(one, "scope", None))
            if text in known or any(name.startswith(text + "/")
                                    for name in known):
                continue
            unknown.append({"hold_id": getattr(one, "hold_id", None),
                            "scope": getattr(one, "scope", None),
                            "why": "hold_scope_unknown"})
        return unknown

    def _lane_blocked(self, lane, incidents_part, open_rows, ticket=None):
        if incidents_part["state"] != "read":
            return "incidents_" + incidents_part["state"]
        for row in open_rows:
            if self._scope_covers(getattr(row, "lane", None)
                                  if not hasattr(row, "keys")
                                  else row["lane"], lane, ticket, None):
                return f"lane_blocked:{row['id']}"
        return None

    def _custody(self, lane, ticket, incidents_part, open_rows):
        """require_custody for the lane and each parent, by the one rule (E a)."""
        blocked = self._lane_blocked(lane, incidents_part, open_rows)
        if blocked is not None:
            return "custody_refused:" + blocked
        if lane:
            parts = lane.split("/")
            for cut in range(1, len(parts)):
                parent = "/".join(parts[:cut])
                if self._lane_blocked(parent, incidents_part, open_rows):
                    return "custody_refused:parent_lane"
        try:
            incidents_store.require_custody(self._conn, lane=lane,
                                            target=ticket)
        except Exception as exc:
            return "custody_refused:%s" % (
                getattr(exc, "code", None) or type(exc).__name__)
        return None

    # -- the snapshot ------------------------------------------------------
    def publish(self):
        """One snapshot per tick; the tick and its hash live in `snapshots`.

        The tick is claimed by the insert itself (inside one unit), so two
        governors at once take different ticks and neither raises.
        """
        self._require_open("publish")
        self.state_root.mkdir(parents=True, exist_ok=True)
        payload = self.payload()
        path = str(state_service.snapshot_path(self.state_root))
        for _attempt in range(5):
            with self._unit("publish") as conn:
                row = conn.execute("SELECT MAX(tick) FROM snapshots").fetchone()
                tick = (int(row[0]) if row and row[0] is not None else 0) + 1
                try:
                    conn.execute(
                        "INSERT INTO snapshots(tick, tick_at, path, sha256) "
                        "VALUES(?, ?, ?, ?)",
                        (tick, _utc(self._clock()), path, "pending"))
                except sqlite3.IntegrityError:
                    continue
            written = state_service.write_snapshot(self.state_root, payload,
                                                   tick)
            digest = hashlib.sha256(Path(written).read_bytes()).hexdigest()
            with self._unit("publish") as conn:
                conn.execute("UPDATE snapshots SET sha256=? WHERE tick=?",
                             (digest, tick))
            return payload
        raise CommandsRefused("publish", ifc.SCHEMA_REFUSED,
                              "the tick would not settle")

    def payload(self):
        """What the board renders: the register and the ledger, read or named."""
        tickets = {}
        for row in self._conn.execute(
                "SELECT DISTINCT entity_id FROM events WHERE "
                "entity_type='ticket' ORDER BY entity_id"):
            tickets[row["entity_id"]] = self._ledger.current_state(
                self._conn, "ticket", row["entity_id"])
        holds_part, active_holds = self._read_holds()
        incidents_part, open_rows = self._read_incidents()
        grants_part = self._read_grants()
        pending = self._conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents WHERE state IN "
            "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')").fetchone()[0]
        deviations = []
        found = []
        for event in self._conn.execute(
                "SELECT payload FROM events WHERE entity_type='spool_request' "
                "AND json_extract(payload, '$.verb')='reconcile' "
                "ORDER BY seq DESC LIMIT 1"):
            try:
                answer = (json.loads(event["payload"] or "{}").get(
                    "answer") or {})
                deviations = answer.get("deviations") or []
                found = answer.get("found") or []
            except ValueError:
                deviations = [{"unreadable": "the last reconcile event"}]
                found = [{"key": "", "why": "the last reconcile event"}]
        leases_part = self._held_leases()[0]
        unknown_holds = self._unknown_hold_scopes(
            active_holds, [key for key in tickets], None)
        try:
            restored = _part(True, value=resume.restore_state(self._conn))
        except Exception as exc:
            restored = _part(unreadable=getattr(exc, "code", None)
                             or ifc.SCHEMA_REFUSED)
        if restored["state"] == "read" and \
                restored["value"].get("state") != "none":
            # the board shows what every reconcile since the restore found, not
            # only what the last one happened to ask about (R11)
            try:
                found = self._restore_reading([], [])["found"]
            except CommandsRefused as exc:
                found = [{"key": "", "why": "unreadable",
                          "detail": exc.detail or exc.code}]
        return {
            "tickets": tickets,
            "register_revision": self._revision(None),
            "holds": holds_part,
            "held": self._read_held_reasons(),
            "incidents": incidents_part,
            "grants": grants_part,
            "leases": leases_part,
            "restored": restored,
            "found": found,
            "hold_scope_unknown": unknown_holds,
            "open_remote_writes": int(pending),
            "deviations": deviations,
            "not_checked": NOT_CHECKED_TEXT,
            "ledger_head": self._ledger.chain_head(self._conn),
            "tracker_read_at": self._last_read("tracker_read"),
            "restriction_read_at": self._last_read("restriction_read"),
            "anchor": self._last_fact("anchor_state"),
            "store": str(self.db_path),
            "parts": self._parts()}

    def _last_read(self, kind):
        """When the governor last made one of its own reads (views' figures)."""
        row = self._conn.execute(
            "SELECT at FROM events WHERE entity_type=? ORDER BY seq DESC "
            "LIMIT 1", (kind,)).fetchone()
        return None if row is None else row["at"]

    def _last_fact(self, entity_type):
        """The newest event of one figure kind as data, or None."""
        import json
        row = self._conn.execute(
            "SELECT payload FROM events WHERE entity_type=? ORDER BY seq DESC "
            "LIMIT 1", (entity_type,)).fetchone()
        if row is None:
            return None
        try:
            body = json.loads(row["payload"] or "{}")
        except ValueError:
            return {"state": "unreadable"}
        return body if isinstance(body, dict) else None

    def _read_held_reasons(self):
        """The lanes held by a reason, with why (K2: on the board, not only in a log)."""
        latest = {}
        for row in self._conn.execute(
                "SELECT entity_id, payload FROM events WHERE "
                "entity_type='wake_reason' ORDER BY seq"):
            try:
                body = json.loads(row["payload"] or "{}")
            except ValueError:
                continue
            if isinstance(body, dict) and body.get("reason_id"):
                latest[(row["entity_id"], body["reason_id"])] = body
        return [{"lane": lane, "reason_id": body.get("reason_id"),
                 "why": body.get("why"), "failure": body.get("failure"),
                 "at": body.get("at")}
                for (lane, _reason), body in sorted(latest.items())
                if body.get("state") == "held"]

    def _parts(self):
        """The named parts the handlers add; one that cannot be read is named."""
        out = {}
        for name, reader in sorted(self._snapshot_parts.items()):
            try:
                out[name] = reader(self._conn)
            except Exception as exc:
                out[name] = {"unreadable": getattr(exc, "code", None)
                             or type(exc).__name__,
                             "detail": str(exc)[:200]}
        return out

    def _read_grants(self):
        """Grants by id, each through the register; a missing row is named.

        While the store holds an unaccepted restore, a live grant is shown as
        `OUTCOME_UNKNOWN` (R11): the register already hands out none of them, and
        the board must not say `active` about a grant that cannot be used.
        """
        if self._register is None:
            return _part()
        ids = [row[0] for row in self._conn.execute("SELECT id FROM grants")]
        for row in self._conn.execute("SELECT entity_id FROM events WHERE "
                                      "entity_type='grant'"):
            if row[0] not in ids:
                ids.append(row[0])
        try:
            marker = resume.restore_state(self._conn)
        except Exception as exc:
            return _part(unreadable=getattr(exc, "code", None)
                         or ifc.SCHEMA_REFUSED)
        held = marker.get("state") == "unaccepted"
        found, unreadable = [], None
        for grant_id in sorted(ids):
            try:
                one = self._register.grant(grant_id)
            except Exception as exc:
                unreadable = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
                continue
            state = ("expired" if one.expires_at
                     and str(one.expires_at) <= _utc(self._clock())
                     else one.state)
            if held and state == "active":
                state = "OUTCOME_UNKNOWN"
            found.append({"grant_id": one.grant_id, "scope": one.scope,
                          "state": state, "expires_at": one.expires_at})
        if unreadable is not None:
            return _part(unreadable=unreadable)
        return _part(True, value=found)


def _operational(call, exc):
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return CommandsRefused(call, ifc.LOCK_HELD, f"the store is held: {exc}")
    return CommandsRefused(call, ifc.SCHEMA_REFUSED,
                           f"{type(exc).__name__}: {exc}")
