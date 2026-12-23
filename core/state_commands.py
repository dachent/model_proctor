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
import state_service

INTERFACE = "StateCommands"
VERBS = ("init", "reconcile", "next")
GOVERNOR_ROLE = "governor"
GOVERNOR_ACTOR = "governor"
OPEN_STATES = ("INTENDED", "WRITTEN", "OUTCOME_UNKNOWN")
# One closed table: a ticket's state names the action a session would take.
ACTION_OF = {"PLAN_VERIFIED": "code", "CODING": "code", "VERIFY": "verify",
             "REVIEW": "review", "INTEGRATE": "merge"}
WORK_STATES = tuple(ACTION_OF)
ACTIONS = tuple(sorted(set(ACTION_OF.values())))
LANE_SHAPE = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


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


def _canonical(request):
    body = state_service.request_body(request)
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def _digest_of(body_text):
    return hashlib.sha256(body_text.encode("utf-8")).hexdigest()


class StateCommands:
    def __init__(self, db_path, spool_root, state_root, *, role=GOVERNOR_ROLE,
                 actor=GOVERNOR_ACTOR, ledger=None, register=None, leases=None,
                 writer=None, adapter=None, tracker=None, clock=None,
                 incidents_dir=None):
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
        # `incidents_dir` is accepted for callers of the earlier shape; the
        # incidents are read from the store on this connection (R5), never from
        # a directory or the JSON file.
        self.incidents_dir = incidents_dir
        self._tick = None
        self._checked = False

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
        """Handle every request file by itself; publish one snapshot per tick."""
        self._require_governor("take")
        answers, named = [], []
        named.extend(self._bad_names())
        self._recover(named)
        for sid, request_id, path in self._request_files():
            if not LANE_SHAPE.match(sid) or not LANE_SHAPE.match(request_id):
                continue    # already named by _bad_names (N2)
            try:
                answer = self._apply_file(sid, request_id, path)
            except CommandsRefused as exc:
                answer = self._guard_refused(sid, request_id, exc)
            except BaseException as exc:
                answer = self._guard_refused(
                    sid, request_id,
                    CommandsRefused("take", ifc.REQUEST_INVALID,
                                    f"{type(exc).__name__}: {exc}"))
            if answer is None:
                named.append({"path": str(path),
                              "why": "no answer could be written"})
            else:
                answers.append(answer)
        try:
            self.publish()
        except Exception as exc:
            named.append({"path": str(self.state_root),
                          "why": f"the snapshot was not written: "
                                 f"{type(exc).__name__}: {exc}"})
        self._checked = True
        return answers, named

    def _guard_refused(self, sid, request_id, exc):
        if exc.code == ifc.LOCK_HELD:
            return None      # the request stays and is retried (N3)
        try:
            return self._refused_file(sid, request_id, exc.code, exc.detail)
        except BaseException:
            return None

    def _request_files(self):
        """Every folder listed once; a name that is not an id is named, not run."""
        if not self.spool_root.is_dir():
            return []
        found = []
        for session in sorted(one for one in self.spool_root.iterdir()
                              if one.is_dir() is True):
            for path in sorted(session.glob("req-*.json")):
                request_id = path.name[len("req-"):-len(".json")]
                found.append((session.name, request_id, path))
        return found

    def _bad_names(self):
        """Folders and files whose names are not identifiers (N2)."""
        bad = []
        if not self.spool_root.is_dir():
            return bad
        for session in self.spool_root.iterdir():
            if not session.is_dir():
                continue
            if not LANE_SHAPE.match(session.name):
                bad.append({"path": str(session),
                            "why": "the folder name is not an identifier"})
                continue
            for path in session.glob("req-*.json"):
                request_id = path.name[len("req-"):-len(".json")]
                if not LANE_SHAPE.match(request_id):
                    bad.append({"path": str(path),
                                "why": "the file name is not an identifier"})
        return bad

    def _recover(self, named):
        """A stored request with no answer file gets it now (R2, N3, R6)."""
        for row in self._conn.execute(
                "SELECT * FROM spool_requests WHERE state='received' "
                "ORDER BY received_at").fetchall():
            name = self.spool_root / str(row["sid"]) / (
                "req-%s.json" % row["request_id"])
            if name.is_file():
                continue    # the file is read by the normal pass
            try:
                request = ifc.StateRequest(
                    request_id=row["request_id"], sid=row["sid"],
                    verb=row["verb"],
                    register_revision=int(row["register_revision"]),
                    ticket_key=row["ticket_key"], payload={},
                    requested_at=row["received_at"],
                    resume_hash=row["resume_hash"])
            except (TypeError, ValueError) as exc:
                named.append({"sid": row["sid"],
                              "request_id": row["request_id"],
                              "why": f"the claimed row cannot be read: {exc}"})
                continue
            try:
                self.apply(request)
            except BaseException as exc:
                named.append({"sid": row["sid"],
                              "request_id": row["request_id"],
                              "why": f"{type(exc).__name__}: {exc}"})
        for row in self._conn.execute(
                "SELECT * FROM spool_requests WHERE state IN "
                "('answered', 'refused') ORDER BY received_at").fetchall():
            try:
                answer = self._answer_from(json.loads(row["answer"] or "{}"))
            except (TypeError, ValueError):
                named.append({"sid": row["sid"],
                              "request_id": row["request_id"],
                              "why": "the stored answer cannot be read"})
                continue
            if not answer.request_id:
                continue
            try:
                if not LANE_SHAPE.match(str(row["sid"])) or not \
                        LANE_SHAPE.match(str(row["request_id"])):
                    named.append({"sid": row["sid"],
                                  "request_id": row["request_id"],
                                  "why": "the stored id is not an identifier"})
                    continue
                path = (self.spool_root / row["sid"]
                        / ("ans-%s.json" % row["request_id"]))
                if path.is_file() and self._checked:
                    continue
                if path.is_file() and not self._same_file(path, answer):
                    self._replace_answer(row["sid"], answer)
                elif not path.is_file():
                    self._write_answer(row["sid"], answer)
            except Exception as exc:
                named.append({"sid": row["sid"],
                              "request_id": row["request_id"],
                              "why": f"{type(exc).__name__}: {exc}"})

    @staticmethod
    def _same_file(path, answer):
        try:
            kept = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return kept == state_service.answer_body(answer)

    def _refused_file(self, sid, request_id, code, detail=None):
        answer = ifc.StateAnswer(request_id=request_id, ok=False, code=code,
                                 payload={"sid": sid, "detail": detail or ""},
                                 answered_at=_utc(self._clock()))
        path = state_service.answer_path(self.spool_root, sid,
                                         answer.request_id)
        try:
            if path.is_file():
                return state_service.read_answer(self.spool_root, sid,
                                                 answer.request_id)
            self._write_answer(sid, answer)
        except Exception:
            return None
        return answer

    def _apply_file(self, sid, request_id, path):
        if not LANE_SHAPE.match(sid) or not LANE_SHAPE.match(request_id):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "the folder or file name is not an "
                                  "identifier")
        done = self._conn.execute(
            "SELECT state, answer FROM spool_requests WHERE sid=? AND "
            "request_id=?", (sid, request_id)).fetchone()
        if done is not None and done["state"] in ("answered", "refused"):
            answer = self._answer_from(json.loads(done["answer"] or "{}"))
            answer_path = self.spool_root / sid / ("ans-%s.json" % request_id)
            if answer_path.is_file() and self._checked:
                return answer       # nothing is read or hashed (N5)
            if answer_path.is_file() and not self._same_file(answer_path,
                                                             answer):
                self._replace_answer(sid, answer)
            elif not answer_path.is_file():
                self._write_answer(sid, answer)
            return answer
        try:
            request = state_service.read_request(path)
        except ifc.InterfaceRefused as exc:
            return self._refused_file(sid, request_id, exc.code, str(exc))
        # the parsed fields as the file states them, never a value we filled in
        digest = _digest_of(_canonical(request))
        if request.sid != sid or request.request_id != request_id:
            return self._refused_file(sid, request_id, ifc.REQUEST_INVALID,
                                      "the file names another request")
        return self.apply(request, digest=digest)

    # -- one request -------------------------------------------------------
    def apply(self, request, digest=None):
        """A request applied once: claim, work outside the lock, record."""
        self._require_governor("apply")
        self._validate(request)
        digest = digest or _digest_of(_canonical(request))
        try:
            claimed = self._claim(request, digest)
        except CommandsRefused as exc:
            if exc.code == ifc.LOCK_HELD:
                # N3: no file, no row state; the request is tried again
                return self._answer(request, ok=False, code=ifc.LOCK_HELD,
                                    payload={"detail": exc.detail or "",
                                             "sid": request.sid})
            return self._refused(request, digest, exc.code, exc.detail)
        if claimed["answer"] is not None:
            answer = self._answer_from(claimed["answer"])
            self._write_answer(request.sid, answer)
            return answer
        try:
            payload = self._dispatch(request)
            ok, code = True, None
        except CommandsRefused as exc:
            payload, ok, code = {"detail": exc.detail or ""}, False, exc.code
        except ifc.InterfaceRefused as exc:
            payload, ok, code = {"detail": str(exc)}, False, exc.code
        except BaseException as exc:
            payload = {"detail": f"{type(exc).__name__}: {exc}"}
            ok, code = False, ifc.REQUEST_INVALID
        if not ok and request.verb == "next":
            payload.setdefault("action", None)
            payload.setdefault("reason", code)
            payload.setdefault("named", [])
            payload.setdefault("hold", None)
            payload.setdefault("blocked", [])
        answer = self._record(request, claimed["revision"], payload, ok, code)
        self._write_answer(request.sid, answer)
        return answer

    def _validate(self, request):
        if not isinstance(request, ifc.StateRequest):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "not a StateRequest")
        if request.verb not in VERBS:
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  f"{request.verb!r} is not one of {VERBS}")
        for name in ("request_id", "sid"):
            value = getattr(request, name)
            if not isinstance(value, str) or not value.strip():
                raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                      f"no {name}")
        if request.ticket_key is not None:
            if not isinstance(request.ticket_key, str) \
                    or not request.ticket_key.strip():
                raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                      "a ticket key is text")
        if not isinstance(request.payload, dict):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "the payload is an object")
        revision = request.register_revision
        if isinstance(revision, bool) or not isinstance(revision, int) \
                or revision < 0:
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "the register revision is a whole number")
        try:
            _canonical(request)
        except Exception as exc:
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  f"the request cannot be stored: {exc}") \
                from None

    def _claim(self, request, digest):
        """Phase (a): the row, the revision checks, the digest — one unit."""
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
                if stored["state"] == "received":
                    kept = {}
                if kept:
                    return {"answer": kept, "revision": None}
            current = self._revision(request.ticket_key)
            if request.register_revision > current:
                raise CommandsRefused(
                    "apply", ifc.REQUEST_INVALID,
                    f"the request carries revision {request.register_revision}, "
                    f"newer than the register's {current}")
            if request.register_revision < current:
                answer = self._answer(
                    request, ok=False, code=ifc.STALE_REVISION,
                    payload={"carried": request.register_revision,
                             "current": current})
                self._store(conn, request, answer, digest, "refused")
                return {"answer": dict(state_service.answer_body(answer),
                                       request_sha256=digest),
                        "revision": current}
            resumed = self._issued_resume(conn, request.sid)
            if resumed is not None and request.resume_hash != resumed:
                answer = self._answer(
                    request, ok=False, code=ifc.STALE_REVISION,
                    payload={"resume_hash_required": True,
                             "current": current})
                self._store(conn, request, answer, digest, "refused")
                return {"answer": dict(state_service.answer_body(answer),
                                       request_sha256=digest),
                        "revision": current}
            if stored is None:
                conn.execute(
                    "INSERT INTO spool_requests(request_id, sid, verb, "
                    "register_revision, ticket_key, resume_hash, received_at, "
                    "state, answer) VALUES(?, ?, ?, ?, ?, ?, ?, 'received', "
                    "?)", (request.request_id, request.sid, request.verb,
                           request.register_revision, request.ticket_key,
                           request.resume_hash, _utc(self._clock()),
                           json.dumps({"request_sha256": digest})))
            else:
                conn.execute(
                    "UPDATE spool_requests SET state='received' WHERE sid=? "
                    "AND request_id=?", (request.sid, request.request_id))
            return {"answer": None, "revision": current}

    def _record(self, request, revision, payload, ok, code):
        """Phase (c): the ledger event and the answer row, one unit."""
        answer = self._answer(request, ok=ok, code=code, payload=payload,
                              revision=revision)
        digest = None
        with self._unit("apply") as conn:
            row = conn.execute(
                "SELECT answer FROM spool_requests WHERE sid=? AND "
                "request_id=?", (request.sid, request.request_id)).fetchone()
            if row is not None:
                digest = json.loads(row["answer"] or "{}").get("request_sha256")
            try:
                self._event(conn, request, payload, ok)
            except ifc.InterfaceRefused as exc:
                # another governor recorded this request first: its row is the
                # answer, and this one does not overwrite it (N3)
                if exc.code != ifc.DUPLICATE_EVENT:
                    raise CommandsRefused("apply", exc.code, str(exc)) from None
                kept = conn.execute(
                    "SELECT state, answer FROM spool_requests WHERE sid=? "
                    "AND request_id=?", (request.sid,
                                         request.request_id)).fetchone()
                if kept is None or kept["state"] == "received":
                    raise CommandsRefused("apply", ifc.REQUEST_ID_REUSED,
                                          "another governor is recording this "
                                          "request") from None
                return self._answer_from(json.loads(kept["answer"]))
            body = dict(state_service.answer_body(answer))
            body["request_sha256"] = digest or _digest_of(_canonical(request))
            conn.execute(
                "UPDATE spool_requests SET state=?, answer=? WHERE sid=? AND "
                "request_id=?",
                ("answered" if ok else "refused",
                 json.dumps(body, sort_keys=True), request.sid,
                 request.request_id))
        return answer

    def _answer(self, request, *, ok, code, payload, revision=None):
        body = dict(payload or {})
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

    def _write_answer(self, sid, answer):
        """The answer file; the final row wins over a different file (N3)."""
        path = state_service.answer_path(self.spool_root, sid,
                                         answer.request_id)
        if path.exists():
            if self._same_file(path, answer):
                return path
            return self._replace_answer(sid, answer)
        body = state_service.answer_body(answer)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix=".ans-", dir=str(path.parent))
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
        return path

    def _replace_answer(self, sid, answer):
        """Replace a file that differs from the row (N3)."""
        path = state_service.answer_path(self.spool_root, sid,
                                         answer.request_id)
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
        return path

    def _refused(self, request, digest, code, detail=None):
        """A refusal decided before the row could be written (or overwritten)."""
        answer = self._answer(request, ok=False, code=code,
                              payload={"detail": detail or "",
                                       "sid": request.sid})
        with self._unit("apply") as conn:
            row = conn.execute(
                "SELECT 1 FROM spool_requests WHERE sid=? AND request_id=?",
                (request.sid, request.request_id)).fetchone()
            body = dict(state_service.answer_body(answer))
            body["request_sha256"] = digest
            if row is None:
                self._store(conn, request, answer, digest, "refused")
            else:
                conn.execute(
                    "UPDATE spool_requests SET state='refused', answer=? "
                    "WHERE sid=? AND request_id=?",
                    (json.dumps(body, sort_keys=True), request.sid,
                     request.request_id))
        self._write_answer(request.sid, answer)
        return answer

    def _store(self, conn, request, answer, digest, state):
        body = dict(state_service.answer_body(answer))
        body["request_sha256"] = digest
        try:
            conn.execute(
                "INSERT INTO spool_requests(request_id, sid, verb, "
                "register_revision, ticket_key, resume_hash, received_at, "
                "state, answer) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request.request_id, request.sid, request.verb,
                 request.register_revision, request.ticket_key,
                 request.resume_hash, _utc(self._clock()), state,
                 json.dumps(body, sort_keys=True)))
        except sqlite3.IntegrityError:
            # the same request, claimed earlier and now answered: the row is
            # updated, never duplicated (the digest was checked upstream)
            conn.execute(
                "UPDATE spool_requests SET state=?, answer=?, received_at=? "
                "WHERE sid=? AND request_id=?",
                (state, json.dumps(body, sort_keys=True),
                 _utc(self._clock()), request.sid, request.request_id))

    def _event(self, conn, request, payload, ok):
        entity = f"{request.sid}/{request.request_id}"
        event = ifc.Event(
            event_id="spool-" + hashlib.sha256(
                (entity + ":" + request.verb).encode("utf-8")).hexdigest()[:24],
            kind="decision" if ok else "refusal", entity_type="spool_request",
            entity_id=entity, at=_utc(self._clock()), actor=self.actor,
            actor_role=self.role, ticket_key=request.ticket_key,
            register_revision=request.register_revision,
            payload={"verb": request.verb, "ok": ok,
                     "answer": {k: payload.get(k) for k in
                                ("intents", "deviations", "action", "reason",
                                 "complete") if k in payload}})
        self._ledger.append(conn, event,
                            self._ledger.current_revision(
                                conn, "spool_request", entity))

    def _revision(self, ticket_key):
        if self._register is None:
            return 0
        return int(self._register.revision(ticket_key))

    def _issued_resume(self, conn, sid):
        row = conn.execute("SELECT resume_issued_hash FROM sessions WHERE "
                           "sid=?", (sid,)).fetchone()
        return row["resume_issued_hash"] if row is not None else None

    # -- the verbs ---------------------------------------------------------
    def _dispatch(self, request):
        if request.verb == "init":
            return self._init(request)
        if request.verb == "reconcile":
            return self._reconcile(request)
        return self._next(request)

    def _init(self, request):
        holder = f"{self.actor}:{request.sid}:{request.request_id}"
        before = state_service.read_snapshot(self.state_root)
        try:
            with state_service.init_lock(self.state_root, holder):
                pass
        except ifc.InterfaceRefused as exc:
            raise CommandsRefused("init", exc.code, str(exc)) from None
        return {"initialized": True, "holder": holder,
                "store": str(self.db_path),
                "checked": {"snapshot_reason": before.reason,
                            "snapshot_stale": before.stale,
                            "snapshot_tick": before.tick}}

    def _reconcile(self, request):
        """Phase (b) of a reconcile: no transaction is open here (R6)."""
        payload = {"intents": [], "leases": _part(), "deviations": [],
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
        payload["complete"] = bool(payload["settled"]) and             self._writer is not None and self._adapter is not None
        return payload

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
        if ledger_state is not None and view.state != ledger_state:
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
        answered_tickets = [one for one in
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
        chosen_action, gating = None, None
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
                named.append({"ticket": ticket,
                              "why": f"gated_by_hold:{hold_id}"})
                continue
            blocked = self._lane_blocked(lane, incidents_part, open_rows)
            if blocked is not None:
                named.append({"ticket": ticket, "why": blocked})
                continue
            custody = self._custody(lane, ticket)
            if custody is not None:
                named.append({"ticket": ticket, "why": custody})
                continue
            chosen = {"ticket": ticket, "lane": lane, "state": state,
                      "action": action, "gated": False}
            chosen_action = action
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
    def _scope_covers(scope, lane, ticket, action):
        """A hold on a lane covers its children; one on a sprint covers it."""
        if scope in (ticket, action):
            return True
        if not lane:
            return False
        return lane == scope or lane.startswith(scope + "/")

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
        """A hold on nothing this session can name gates nothing, and says so."""
        known = set(tickets) | set(ACTIONS) | {lane}
        if lane:
            known |= {lane.split("/")[0]}
        unknown = []
        for one in active_holds:
            if one.scope in known or any(
                    str(ticket).startswith(one.scope + "/")
                    for ticket in tickets):
                continue
            unknown.append({"hold_id": one.hold_id, "scope": one.scope,
                            "why": "hold_scope_unknown"})
        return unknown

    def _lane_blocked(self, lane, incidents_part, open_rows):
        if incidents_part["state"] != "read":
            return "incidents_" + incidents_part["state"]
        for row in open_rows:
            if self._scope_covers(str(row["lane"]), lane, None, None):
                return f"lane_blocked:{row['id']}"
        return None

    def _custody(self, lane, ticket):
        """require_custody for the lane and each parent lane (N1)."""
        families = [lane]
        if lane:
            parts = lane.split("/")
            for cut in range(1, len(parts)):
                families.append("/".join(parts[:cut]))
        for one in families:
            try:
                incidents_store.require_custody(self._conn, lane=one,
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
        for event in self._conn.execute(
                "SELECT payload FROM events WHERE entity_type='spool_request' "
                "AND json_extract(payload, '$.verb')='reconcile' "
                "ORDER BY seq DESC LIMIT 1"):
            try:
                deviations = (json.loads(event["payload"] or "{}").get(
                    "answer") or {}).get("deviations") or []
            except ValueError:
                deviations = [{"unreadable": "the last reconcile event"}]
        leases_part = self._held_leases()[0]
        unknown_holds = self._unknown_hold_scopes(
            active_holds, [key for key in tickets], None)
        return {
            "tickets": tickets,
            "register_revision": self._revision(None),
            "holds": holds_part,
            "incidents": incidents_part,
            "grants": grants_part,
            "leases": leases_part,
            "hold_scope_unknown": unknown_holds,
            "open_remote_writes": int(pending),
            "deviations": deviations,
            "ledger_head": self._ledger.chain_head(self._conn),
            "store": str(self.db_path)}

    def _read_grants(self):
        """Grants by id, each through the register; a missing row is named."""
        if self._register is None:
            return _part()
        ids = [row[0] for row in self._conn.execute("SELECT id FROM grants")]
        for row in self._conn.execute("SELECT entity_id FROM events WHERE "
                                      "entity_type='grant'"):
            if row[0] not in ids:
                ids.append(row[0])
        found, unreadable = [], None
        for grant_id in sorted(ids):
            try:
                one = self._register.grant(grant_id)
            except Exception as exc:
                unreadable = getattr(exc, "code", None) or ifc.SCHEMA_REFUSED
                continue
            found.append({"grant_id": one.grant_id, "scope": one.scope,
                          "state": "expired" if one.expires_at
                          and str(one.expires_at)
                          <= _utc(self._clock()) else one.state,
                          "expires_at": one.expires_at})
        if unreadable is not None:
            return _part(unreadable=unreadable)
        return _part(True, value=found)


def _operational(call, exc):
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return CommandsRefused(call, ifc.LOCK_HELD, f"the store is held: {exc}")
    return CommandsRefused(call, ifc.SCHEMA_REFUSED,
                           f"{type(exc).__name__}: {exc}")
