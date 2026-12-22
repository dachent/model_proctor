#!/usr/bin/env python3
"""state_commands — the governor's side of the spool (P01: LED-1, LED-2, AUT-1).

One request is one unit: `BEGIN IMMEDIATE` on the ledger's connection, the
request row, the verb's effect and its ledger event, then `COMMIT`; the answer
file is written afterwards and is derived again from the row when it is missing,
so a kill between the commit and the file loses nothing and a restart finds the
answer. The same request id with the same content gets the stored answer; the
same id with other content is `request_id_reused`.

The verbs are `init`, `reconcile` and `next`. Only the governor role may apply
one: an agent's request is refused, and because all agents share one Windows
login the direct file write is *possible* (S1a probes and reports it, 3.1).

The snapshot rendered for `status`/`next`/`doctor` comes from the ledger alone;
a tracker that disagrees is reported as a deviation and never rendered as state.
"""
import hashlib
import json
import sqlite3
import time
from pathlib import Path

import interfaces as ifc
import ledger as ledger_module
import state_service

INTERFACE = "StateCommands"
VERBS = ("init", "reconcile", "next")
GOVERNOR_ROLE = "governor"
GOVERNOR_ACTOR = "governor"
SPOOL_STATES = ("received", "answered", "refused", "expired")
EVENT_OF = {"init": "decision", "reconcile": "decision", "next": "decision"}


def _now(at=None):
    return at or time.strftime("%Y-%m-%dT%H:%M:%S")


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


def _digest(request):
    body = state_service.request_body(request)
    text = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class StateCommands:
    """Applies spool requests once each and publishes the ledger's snapshot."""

    def __init__(self, db_path, spool_root, state_root, *, role=GOVERNOR_ROLE,
                 actor=GOVERNOR_ACTOR, ledger=None, register=None, leases=None,
                 writer=None, adapter=None, tracker=None, incidents_dir=None,
                 clock=None):
        self.db_path = Path(db_path)
        self.spool_root = Path(spool_root)
        self.state_root = Path(state_root)
        self.role = role
        self.actor = actor
        self._clock = clock or _now
        self._ledger = ledger or ledger_module.Ledger.open(self.db_path)
        self._owns_ledger = ledger is None
        self._conn = self._ledger.connection()
        self._register = register
        self._leases = leases
        self._writer = writer
        self._adapter = adapter
        self._tracker = tracker
        self._incidents_dir = incidents_dir
        self._tick = 0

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

    # -- one unit ----------------------------------------------------------
    class _Unit:
        def __init__(self, conn, call):
            self.conn = conn
            self.call = call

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

    # -- requests ----------------------------------------------------------
    def take(self):
        """Apply every readable request file; returns (answered, unreadable)."""
        self._require_governor("take")
        answers, unreadable = [], []
        if not self.spool_root.is_dir():
            return answers, unreadable
        for session in sorted(one for one in self.spool_root.iterdir()
                              if one.is_dir()):
            for path in sorted(session.glob("req-*.json")):
                try:
                    request = state_service.read_request(path)
                except ifc.InterfaceRefused as exc:
                    unreadable.append({"path": str(path), "code": exc.code})
                    continue
                answers.append(self.apply(request))
        return answers, unreadable

    def apply(self, request):
        """One request, one unit; returns its StateAnswer."""
        self._require_governor("apply")
        if not isinstance(request, ifc.StateRequest):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "not a StateRequest")
        if request.verb not in VERBS:
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  f"{request.verb!r} is not one of {VERBS}")
        if request.register_revision is None or isinstance(
                request.register_revision, bool) or not isinstance(
                    request.register_revision, int):
            raise CommandsRefused("apply", ifc.REQUEST_INVALID,
                                  "a request carries the register revision it "
                                  "loaded, as a whole number")
        digest = _digest(request)
        with self._unit("apply") as conn:
            stored = conn.execute(
                "SELECT * FROM spool_requests WHERE sid=? AND request_id=?",
                (request.sid, request.request_id)).fetchone()
            if stored is not None:
                kept = json.loads(stored["answer"] or "{}")
                if kept.get("request_sha256") != digest:
                    raise CommandsRefused(
                        "apply", ifc.REQUEST_ID_REUSED,
                        f"{request.request_id} was used by another request; "
                        f"an id is used once")
                return self._answer_from(kept)
            current = self._revision(request.ticket_key)
            if request.register_revision < current:
                answer = ifc.StateAnswer(
                    request_id=request.request_id, ok=False,
                    code=ifc.STALE_REVISION,
                    payload={"carried": request.register_revision,
                             "current": current},
                    answered_at=_now(self._clock()), register_revision=current)
                self._record(conn, request, answer, digest, "refused")
                stored_answer = answer
            else:
                try:
                    payload = self._dispatch(request)
                except CommandsRefused as exc:
                    answer = ifc.StateAnswer(
                        request_id=request.request_id, ok=False, code=exc.code,
                        payload={"detail": exc.detail} if exc.detail else {},
                        answered_at=_now(self._clock()),
                        register_revision=current)
                    self._record(conn, request, answer, digest, "refused")
                    stored_answer = answer
                else:
                    self._event(conn, request, payload)
                    answer = ifc.StateAnswer(
                        request_id=request.request_id, ok=True, payload=payload,
                        answered_at=_now(self._clock()),
                        register_revision=current)
                    self._record(conn, request, answer, digest, "answered")
                    stored_answer = answer
        self._publish_answer(request, stored_answer)
        self.publish()
        return stored_answer

    def _revision(self, ticket_key):
        if self._register is None:
            return 0
        return int(self._register.revision(ticket_key))

    def _record(self, conn, request, answer, digest, state):
        body = dict(state_service.answer_body(answer))
        body["request_sha256"] = digest
        try:
            conn.execute(
                "INSERT INTO spool_requests(request_id, sid, verb, "
                "register_revision, ticket_key, resume_hash, received_at, "
                "state, answer) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request.request_id, request.sid, request.verb,
                 request.register_revision, request.ticket_key,
                 request.resume_hash, _now(self._clock()), state,
                 json.dumps(body, sort_keys=True)))
        except sqlite3.IntegrityError:
            raise CommandsRefused("apply", ifc.REQUEST_ID_REUSED,
                                  "another writer recorded this request") \
                from None

    @staticmethod
    def _answer_from(body):
        return ifc.StateAnswer(
            request_id=body.get("request_id"), ok=bool(body.get("ok")),
            code=body.get("code"), payload=body.get("payload") or {},
            answered_at=body.get("answered_at") or "",
            register_revision=body.get("register_revision"))

    def _publish_answer(self, request, answer):
        """The answer file, for a request that came through the spool.

        A direct `apply` has no request file, so there is no session to answer
        in; the answer is in the row either way.
        """
        if not state_service.request_path(self.spool_root, request.sid,
                                          request.request_id).exists():
            return None
        path = state_service.answer_path(self.spool_root, request.sid,
                                         request.request_id)
        if path.exists():
            return path
        return state_service.write_answer(self.spool_root, answer)

    def _event(self, conn, request, payload):
        entity = f"{request.sid}/{request.request_id}"
        event = ifc.Event(
            event_id="spool-" + hashlib.sha256(
                (entity + ":" + request.verb).encode("utf-8")).hexdigest()[:24],
            kind=EVENT_OF[request.verb], entity_type="spool_request",
            entity_id=entity, at=_now(self._clock()), actor=self.actor,
            actor_role=self.role, ticket_key=request.ticket_key,
            register_revision=request.register_revision,
            payload={"verb": request.verb, "answer": payload})
        self._ledger.append(conn, event,
                            self._ledger.current_revision(
                                conn, "spool_request", entity))

    # -- the verbs ---------------------------------------------------------
    def _dispatch(self, request):
        if request.verb == "init":
            return self._init(request)
        if request.verb == "reconcile":
            return self._reconcile(request)
        return self._next(request)

    def _init(self, request):
        holder = f"{self.actor}:{request.sid}:{request.request_id}"
        try:
            with state_service.init_lock(self.state_root, holder,
                                         now=_now(self._clock())):
                pass
        except ifc.InterfaceRefused as exc:
            raise CommandsRefused("init", exc.code, str(exc)) from None
        return {"initialized": True, "holder": holder,
                "store": str(self.db_path)}

    def _reconcile(self, request):
        payload = {"intents": [], "leases": [], "deviations": []}
        if self._writer is not None and self._adapter is not None:
            for outcome in self._writer.reconcile(self._adapter):
                payload["intents"].append({
                    "key": outcome.intent.key, "state": outcome.intent.state,
                    "why": outcome.why})
        if self._leases is not None:
            for lease in self._leases.held():
                payload["leases"].append({
                    "lease_id": lease.lease_id, "kind": lease.kind,
                    "scope": lease.scope, "ends_at": lease.ends_at})
        for key in (request.payload or {}).get("tickets") or ():
            payload["deviations"].extend(self._deviations(key))
        return payload

    def _deviations(self, ticket_key):
        ledger_state = self._ledger.current_state(self._conn, "ticket",
                                                  ticket_key)
        if self._tracker is None:
            return []
        try:
            view = self._tracker.read_ticket(ticket_key)
        except Exception as exc:
            return [{"ticket": ticket_key, "ledger": ledger_state,
                     "tracker": f"unreadable: {type(exc).__name__}"}]
        if ledger_state is not None and view.state != ledger_state:
            return [{"ticket": ticket_key, "ledger": ledger_state,
                     "tracker": view.state}]
        return []

    def _next(self, request):
        import incidents
        import resume
        holds = []
        if self._register is not None:
            try:
                holds = list(self._register.holds())
            except Exception:
                holds = []
        leases = list(self._leases.held()) if self._leases is not None else []
        items, blocked = [], []
        for item in (request.payload or {}).get("items") or ():
            lane = item.get("lane") if isinstance(item, dict) else None
            if lane and self._incidents_dir is not None:
                try:
                    incidents.require_lane(self._incidents_dir, lane)
                except incidents.LaneBlocked as exc:
                    blocked.append({"lane": lane, "incidents": list(exc.incident_ids),
                                    "why": exc.reason})
                    continue
            items.append(item)
        action = resume.plan_next(self._conn, holds=holds, leases=leases,
                                  items=items, at=_now(self._clock()))
        chosen = action.get("action") or {}
        if chosen.get("custody") and self._incidents_dir is not None:
            try:
                incidents.require_custody(self._incidents_dir,
                                          lane=chosen.get("lane"),
                                          target=chosen.get("custody"))
            except Exception as exc:
                blocked.append({"lane": chosen.get("lane"),
                                "custody": chosen.get("custody"),
                                "why": str(exc)})
                action = {"action": None, "hold": action.get("hold"),
                          "gated": action.get("gated"),
                          "reason": "custody_refused"}
        action["blocked"] = blocked
        return action

    # -- the snapshot ------------------------------------------------------
    def publish(self, at=None):
        """Write the snapshot from the ledger; returns it."""
        self._require_open("publish")
        self._tick += 1
        self.state_root.mkdir(parents=True, exist_ok=True)
        payload = self.payload()
        state_service.write_snapshot(self.state_root, payload, self._tick,
                                     at=_now(self._clock() if at is None else at))
        return payload

    def payload(self):
        """What the board renders: the ledger's own state, and nothing else."""
        tickets = {}
        rows = self._conn.execute(
            "SELECT DISTINCT entity_id FROM events WHERE entity_type='ticket' "
            "ORDER BY entity_id").fetchall()
        for row in rows:
            tickets[row["entity_id"]] = self._ledger.current_state(
                self._conn, "ticket", row["entity_id"])
        holds = []
        grants = 0
        if self._register is not None:
            try:
                holds = [{"hold_id": one.hold_id, "scope": one.scope,
                          "state": one.state} for one in self._register.holds()]
                grants = len(self._register.grants())
            except Exception as exc:
                holds = [{"unreadable": type(exc).__name__}]
        pending = self._conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents WHERE state IN "
            "('INTENDED', 'WRITTEN', 'OUTCOME_UNKNOWN')").fetchone()[0]
        deviations = []
        try:
            last = self._conn.execute(
                "SELECT payload FROM events WHERE entity_type='spool_request' "
                "ORDER BY seq DESC LIMIT 1").fetchone()
            if last is not None:
                body = json.loads(last["payload"] or "{}")
                deviations = (body.get("answer") or {}).get("deviations") or []
        except (sqlite3.Error, ValueError):
            deviations = [{"unreadable": "the last reconcile event"}]
        return {"tickets": tickets, "holds": holds, "grants": grants,
                "open_remote_writes": int(pending), "deviations": deviations,
                "ledger_head": self._ledger.chain_head(self._conn),
                "store": str(self.db_path)}


def _operational(call, exc):
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return CommandsRefused(call, ifc.LOCK_HELD, f"the store is held: {exc}")
    return CommandsRefused(call, ifc.SCHEMA_REFUSED,
                           f"{type(exc).__name__}: {exc}")
