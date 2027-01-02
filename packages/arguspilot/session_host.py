#!/usr/bin/env python3
"""session_host — the one adapter to the Kimi Code host's session API (SES-1).

The calls are the host's own, from `host_api_table.json` (made by
`host_api_table.py` from the description the host serves, version 2.11.0) and
confirmed against the S3 receipt: `GET /api/v1/meta`, `GET /api/v1/sessions`,
`POST /api/v1/sessions`, `GET /api/v1/sessions/{id}`,
`POST /api/v1/sessions/{id}/profile`, `PUT /api/v1/sessions/{id}/prompts/{pid}`
(prompt, and steer with `delivery:"steer"`),
`POST /api/v1/sessions/{id}/prompts/{pid}:abort`,
`POST /api/v1/sessions/{id}:cancel` `{"include_background": true}`,
`GET /api/v1/sessions/{id}/prompts` (the queue), and
`GET /api/v1/sessions/{id}/agents/{agent}/turns`.

**The envelope decides, not the status.** Every answer is
`{code, msg, data, request_id}` and `code == 0` is success; the host answers 200
with a refused `code` (40001, 40101, 50001), so a call reads `code` and names it.
A status of 0 (no answer), a body that is not the envelope, and a 5xx are
`adapter_unknown`: the outcome of that call is **unknown**, never "failed".

**One outcome, always named.** Every call returns `done`, `not_done` or
`unknown`; there is no `None` for two of them. An unknown create keeps its slot
and is settled by the look-up (SES-1), a proven "not created" frees the slot at
once.

**Nothing is created twice.** The intent is written before the create (a ledger
event naming the lease id), the host's listing is read for that lease id before
a create is attempted and again after a lost reply, and a prompt whose reply was
lost is looked up by its own id and resent only when the host restarted or
SES-1's ten readable minutes have passed.

**The lane is the full name.** A session row's lane is `sprint/lane` exactly as
the governor's target names it, and the title (`">> "` plus that name, and one
more `">> "` per child) is made in one place (`title_for`). A lookup compares
the whole title, never a part of it.

**The bearer never leaves.** It is read stripped from the host's token file,
checked for the shape of a token, and used in one header; a token that is not
that shape is refused with constant text, no exception carrying a header leaves
this module, and no record, row or receipt of this module holds it.

Python 3.10, standard library only. No test here calls a real host.
"""
import hmac
import http.client
import json
import re
import socket
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote, urlencode

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parents[1] / "core"
for _path in (str(_HERE), str(_CORE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import host_api_table  # noqa: E402
import host_instances  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import session_import  # noqa: E402

INTERFACE = "session_host"
SessionHostRefused = host_instances.HostRefused
Instance = host_instances.Instance
TABLE = host_api_table.load()
CALLS = TABLE["calls"]
API_VERSIONS = tuple(TABLE["api"].get("versions") or
                     (TABLE["api"]["version"],))
API_VERSION = TABLE["api"]["version"]
OK_CODE = TABLE["api"]["ok_code"]
ENVELOPE = tuple(TABLE["api"]["envelope"])
NAME_PREFIX = session_import.NAME_PREFIX
OUTCOMES = ("done", "not_done", "unknown")
#: AJ-1: the calls that act on a session. A rehearsal sends none of them; the
#: reads (`list`, `meta`, `prompts`, `session`, `turns`) still answer.
WRITE_CALLS = ("abort", "cancel", "create", "prompt", "rename")
#: SES-1: an unknown create or prompt is settled by the look-up; after this many
#: readable minutes it counts as not done, and a prompt may be sent again.
SETTLE_S = 600.0
#: How long a create reply is given before the look-up is called empty.
RECONCILE_WAIT_S = 30.0
#: One overall limit per call, not one per read.
CALL_LIMIT_S = 30.0
DEFAULT_TTL_S = 4 * 60 * 60
#: SQLite's own INTEGER range: a `bootstrap_line` outside it is not a line.
LINE_LIMIT = 2 ** 63 - 1
DEFAULT_AGENT = "main"
TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9._~+/=-]{8,4096}$")
#: The host's own refusal codes, by family: the code decides, never the words.
AUTH_CODES = {40101, 40102, 40103}
NOT_FOUND_CODES = {40401, 40402, 40403}


class _Answer:
    """One answer: the HTTP status, and the parsed body when it is JSON."""

    __slots__ = ("status", "body", "text")

    def __init__(self, status, body=None, text=""):
        self.status = int(status)
        self.body = body if isinstance(body, dict) else {}
        self.text = text or ""

    def __repr__(self):
        return f"Answer(status={self.status}, keys={sorted(self.body)})"


@dataclass(frozen=True)
class SessionRecord:
    session_id: str
    title: str
    activity: str = ""
    metadata: dict = None
    last_turn_outcome: str = None
    busy: bool = None
    #: The host's own last-change time for the session, epoch milliseconds: the
    #: one progress counter a running turn moves (GOV-2's missed-progress fact).
    updated_at: float = None
    #: The workspace the host placed the session in, and the folder it reports
    #: (a start confirms its own folder through these; absent = the host names
    #: none, which is not the same as a different one).
    workspace_id: str = None
    cwd: str = None

    @property
    def lease_id(self):
        return (self.metadata or {}).get("lease_id")

    @property
    def idle(self):
        return self.activity == "idle"


@dataclass(frozen=True)
class Prompts:
    """The host's queue: the active prompt and the queued ones by id."""

    active: dict = None
    queued: tuple = ()

    @property
    def active_id(self):
        return (self.active or {}).get("prompt_id")


@dataclass(frozen=True)
class Outcome:
    """What one call came to: done, not_done or unknown, and why."""

    call: str
    state: str
    detail: str = ""
    code: str = None
    host_code: int = None
    session_id: str = None
    prompt_id: str = None
    slot_id: str = None
    slot_key: str = None
    holds_slot: bool = False
    data: dict = None

    @property
    def done(self):
        return self.state == "done"

    @property
    def not_done(self):
        return self.state == "not_done"

    @property
    def unknown(self):
        return self.state == "unknown"


@dataclass(frozen=True)
class Binding:
    """What one start recorded; `state` decides what the governor may do."""

    lane: str
    lease_id: str
    state: str = "unknown"
    code: str = None
    detail: str = ""
    slot_id: str = None
    slot_key: str = None
    session_id: str = None
    instance_id: str = None
    title: str = None
    read_back: str = None
    reconciled: bool = False
    recreated: bool = False
    waited: bool = False
    holds_slot: bool = False

    @property
    def done(self):
        return self.state == "done"

    @property
    def unknown(self):
        return self.state == "unknown"


def lane_session(conn, lane):
    """The lane's own session: the newest one that is a lane, never a child.

    A child session carries its parent's lane, so a stop by lane finds it, and
    the link is `parent_sid`. "The lane's session" — what a wake, a turn read or
    a close means — is the one with no parent: this is the one place that says
    so, and every reader of `sessions` by lane uses it.
    """
    if conn is None:
        return None
    found = conn.execute(
        "SELECT * FROM sessions WHERE lane=? AND parent_sid IS NULL "
        "ORDER BY imported_at DESC, sid LIMIT 1", (lane,)).fetchone()
    return None if found is None else dict(found)


def title_for(lane, parent_title=None):
    """The one title rule: `">> "` plus the full lane name, or plus its parent.

    `lane` is the full name the governor's targets use (`sprint/lane`); a child's
    title is the parent's title with one more prefix. Nothing compares a part of
    a name: the title is the key.
    """
    if parent_title is not None:
        if not isinstance(parent_title, str) or not parent_title.strip():
            raise SessionHostRefused("title_for", ifc.ARGUMENT_MISSING,
                                     "no parent title", interface=INTERFACE)
        return NAME_PREFIX + parent_title
    if not isinstance(lane, str) or not lane.strip():
        raise SessionHostRefused("title_for", ifc.ARGUMENT_MISSING,
                                 "no lane", interface=INTERFACE)
    return NAME_PREFIX + lane


def _text(value, call, what):
    if not isinstance(value, str) or not value.strip():
        raise SessionHostRefused(call, ifc.ARGUMENT_MISSING, f"no {what}",
                                 interface=INTERFACE)
    return value


def _refuse(call, code, detail=None, status=None, host_code=None):
    refused = SessionHostRefused(call, code, detail, interface=INTERFACE)
    refused.status = status
    refused.host_code = host_code
    return refused


def _outcome(call, state, **kw):
    if state not in OUTCOMES:
        raise ValueError(f"{state!r} is not one of {OUTCOMES}")
    return Outcome(call=call, state=state, **kw)


def _parent_claim(entry):
    """The parent id a line gives (either spelling): `(id, why)`; both empty
    when the line gives none."""
    given = [entry.get(key) for key in ("parent_session_id", "parent_sid")
             if entry.get(key) is not None]
    if not given:
        return None, None
    if any(not isinstance(one, str) or not one.strip() for one in given):
        return None, "the parent id is not a session id"
    if len(set(given)) > 1:
        return None, "the line gives two different parent ids"
    return given[0], None


class HTTPTransport:
    """The shipped transport: loopback HTTP with **one deadline per call**.

    The reader thread owns the socket: the caller waits at most `limit` and then
    calls `shutdown(SHUT_RDWR)` on the socket **before** any close, so a host
    that drips headers or a body — with or without a Content-Length — cannot hold
    the call. The worker then closes its own connection. A connection refused
    before a byte is sent is status -1 (`not_done`, nothing landed); every other
    ending without an envelope is status 0 (`unknown`).
    """

    def __init__(self, limit=CALL_LIMIT_S):
        self.limit = float(limit)

    def __call__(self, instance, method, target, body, headers):
        import threading
        result = []
        holder = {}
        refused = []

        def work():
            connection = None
            try:
                connection = http.client.HTTPConnection(
                    instance.host, instance.port, timeout=self.limit)
                holder["connection"] = connection
                connection.connect()
                holder["sock"] = connection.sock
                payload = None if body is None else json.dumps(body)
                connection.request(method, target, payload, headers)
                holder["sent"] = True
                answer = connection.getresponse()
                raw = answer.read()
                status = answer.status
            except ConnectionRefusedError:
                refused.append(True)
                result.append(_Answer(-1))
                return
            except (OSError, socket.timeout, http.client.HTTPException,
                    ValueError):
                result.append(_Answer(0))
                return
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass
            text = raw.decode("utf-8", "replace")
            if not text.strip():
                result.append(_Answer(status, {}, ""))
                return
            try:
                parsed = json.loads(text)
            except ValueError:
                result.append(_Answer(status, {}, text[:200]))
                return
            result.append(_Answer(status, parsed if isinstance(parsed, dict)
                                  else {}, text[:200]))

        deadline = time.monotonic() + self.limit
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        # a 20 ms margin: the shutdown below costs the clock's own granularity
        worker.join(max(0.0, deadline - time.monotonic() - 0.02))
        if worker.is_alive():
            sock = holder.get("sock")
            if sock is not None:
                # the shutdown runs beside the caller, so the call ends at its
                # deadline and the reader is still released at once
                def abort(sock=sock):
                    try:
                        sock.settimeout(0.0)
                    except OSError:
                        pass
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                threading.Thread(target=abort, daemon=True).start()
            return _Answer(-1) if refused else _Answer(0)
        return result[0] if result else _Answer(0)


#: **The slot table** (H6): one state and one event decide the next state, the
#: slot and the record. Every start path (`bind`, `wake`, `reconcile`, the adopt
#: inside `bind`) goes through it; the code below names the row it takes.
SLOT_TABLE = (
    # (state, event) -> (state, slot, record)
    ("fresh", "start", ("slot_taken", "held", "creating")),
    ("fresh", "lookup_found", ("adopted", "own_or_new", "created")),
    ("fresh", "lookup_failed", ("unknown", "none", "unknown")),
    ("fresh", "connection_refused", ("not_done", "freed", "not_created")),
    ("slot_taken", "create_done_readback_lost",
     ("unknown", "held", "unknown")),
    ("slot_taken", "create_refused", ("not_done", "freed", "not_created")),
    ("slot_taken", "create_unknown", ("unknown", "held", "unknown")),
    ("unknown", "lookup_found", ("adopted", "own_or_new", "created")),
    ("unknown", "lookup_failed", ("unknown", "held", "unknown")),
    ("unknown", "never_landed_after_settle",
     ("not_done", "freed", "record_closed")),
    ("adopted", "row_written", ("done", "own_or_new", "created")),
    ("done", "wake_unknown", ("unknown", "held", "unknown")),
    ("unknown", "restart_lookup_found", ("adopted", "own_or_new", "created")),
)


def slot_rule(state, event):
    """The table's answer for one state and one event; None when there is no row."""
    for want_state, want_event, answer in SLOT_TABLE:
        if want_state == state and want_event == event:
            return answer
    return None


class _SlotStep:
    """One applied row of `SLOT_TABLE`: its state, its slot and its record."""

    def __init__(self, host, lease_id, lane, slot_key, slot_id, state, event,
                 agent_id=None, ttl_seconds=None, **record):
        self.host = host
        self.lease_id = lease_id
        self.lane = lane
        self.slot_key = slot_key
        self.slot_id = slot_id
        self.state = state
        self.event = event
        self.agent_id = agent_id
        self.ttl_seconds = ttl_seconds
        self.record = record

    def run(self):
        answer = slot_rule(self.state, self.event)
        if answer is None:
            raise _refuse("slot", ifc.ILLEGAL_TRANSITION,
                          f"the slot table has no row for "
                          f"({self.state!r}, {self.event!r})")
        state, slot, record = answer
        if slot == "held" and self.slot_id is None:
            self.slot_id = self.host._slot_for(self.lane, self.slot_key)
            if self.slot_id is None:
                taken = self.host._take(self.lane, self.slot_key,
                                        self.agent_id,
                                        self.ttl_seconds
                                        or self.host.ttl_seconds,
                                        self.lease_id)
                self.slot_id = taken.slot_id
        elif slot == "own_or_new" and self.slot_id is None:
            self.slot_id = self.host._slot_for(self.lane, self.slot_key)
            if self.slot_id is None:
                taken = self.host._take(self.lane, self.slot_key,
                                        self.agent_id,
                                        self.ttl_seconds
                                        or self.host.ttl_seconds,
                                        self.lease_id)
                self.slot_id = taken.slot_id
        elif slot == "freed":
            self.host._release(self.slot_id, self.slot_key)
            self.slot_id = None
        self.host._intent(self.lease_id, record, **self.record)
        return state, self.slot_id


class SlotGate:
    """The default slot: the store's own row, without a cap.

    The dynamic cap is `gov/caps.py`'s (P2): it decides, then takes the slot
    through the same `LeaseStore`. A test injects its own gate.
    """

    def __init__(self, leases):
        self.leases = leases

    def take(self, lane, session_id, agent, ttl_seconds, lease_id=None):
        return self.leases.acquire_slot(lane, session_id, agent, ttl_seconds,
                                        lease_id)

    def release(self, slot_id, session_id):
        return self.leases.release_slot(slot_id, session_id)


class SessionHost:
    """The adapter. `instances` reads the host's instance files
    (`host_instances.HostInstances`); `transport` is `(instance, method, path,
    body, headers) -> Answer` (the shipped `HTTPTransport`, or a test's);
    `conn` is the open `control.db`; `slots` is the slot gate; `pages` is
    `(kind, payload) -> None`; `wait` is the stated wait a lost create reply is
    given; `now` is the clock.
    """

    def __init__(self, instances, transport=None, *, conn=None, slots=None,
                 pages=None, wait=None, now=None, ttl_seconds=DEFAULT_TTL_S,
                 settle_s=SETTLE_S, rehearsal=False):
        self.instances = instances
        self.transport = transport or HTTPTransport()
        self.conn = conn
        self.slots = slots
        self.pages = pages
        #: AJ-1: the first tick on a copy is a rehearsal. No session is started,
        #: woken or closed at the host; this adapter's one call is the door.
        self.rehearsal = bool(rehearsal)
        self.wait = wait or time.sleep
        self.now = now or grant_register.utc_now
        self.ttl_seconds = ttl_seconds
        self.settle_s = settle_s
        self._ledger = None
        self.version_unknown = None
        self._paged_version = None

    # -- the ledger: the intent before the call ---------------------------
    def _append(self, event_id, entity, payload):
        if self.conn is None:
            return None
        if self._ledger is None:
            self._ledger = ledger_module.Ledger(conn=self.conn)
        event = ifc.Event(event_id=event_id, kind="session",
                          entity_type="session_intent", entity_id=entity,
                          at=self.now(), actor="governor",
                          payload=payload)
        try:
            with self._ledger.unit(self.conn):
                revision = self._ledger.current_revision(
                    self.conn, "session_intent", entity)
                return self._ledger.append(self.conn, event, revision)
        except sqlite3.Error as exc:
            raise _refuse("intent", ifc.LOCK_HELD,
                          f"the store is busy; the intent was not written "
                          f"({type(exc).__name__})") from None
        except ifc.InterfaceRefused as exc:
            raise _refuse("intent", exc.code, exc.detail) from None

    def _unknown(self, entity, **payload):
        """Record an unknown outcome **with the time it was seen**.

        The settlement is measured from this record, never from a counter inside
        one call: a governor restarted between two calls reads the same time.
        """
        body = dict(payload, phase="unknown", at=self.now(),
                    at_epoch=time.time())
        return self._append("unknown-%s-%s" % (entity.replace(":", "-"),
                                               uuid.uuid4().hex[:12]),
                            entity, body)

    def _unknown_since(self, entity):
        """The epoch of the latest unknown record for `entity`, or None."""
        if self.conn is None:
            return None
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='session_intent' "
            "AND entity_id=? ORDER BY seq DESC", (entity,)).fetchall()
        for row in rows:
            try:
                body = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            phase = body.get("phase")
            if phase != "unknown":
                # the newest record is a settled phase: the unknown is closed
                return None
            if isinstance(body.get("at_epoch"), (int, float)):
                return float(body["at_epoch"])
            return None
        return None

    def _prompt_entity(self, sid, prompt_id):
        return "prompt:%s:%s" % (sid, prompt_id)

    def _intent(self, lease_id, phase, **payload):
        """`creating` before the create, `created`/`not_created` after it."""
        entity = "lease:" + lease_id
        body = dict(payload, phase=phase, at=self.now())
        return self._append("intent-%s-%s-%s" % (lease_id, phase,
                                                 uuid.uuid4().hex[:12]),
                            entity, body)

    # -- the guards -------------------------------------------------------
    def _instance(self, injected=None):
        if injected is None:
            try:
                inst = self.instances.read()
            except SessionHostRefused as exc:
                self._page("host_unreachable", {"detail": exc.code})
                raise
        else:
            inst = injected
        if not self.instances.alive(inst):
            self._page("host_unreachable", {"detail": "the host is not running"})
            raise _refuse("call", ifc.ADAPTER_UNKNOWN, "the host is not running")
        return inst

    def _row_instance(self, sid):
        """The instance a session's row names, so the guard is the row's."""
        if self.conn is None:
            return None
        row = self.conn.execute(
            "SELECT host_instance_id FROM sessions WHERE sid=?", (sid,)
        ).fetchone()
        return None if row is None else row["host_instance_id"]

    def _guard_row(self, inst, sid):
        """The row's instance, looked up once when the host has restarted.

        The guard reads the row, not this process's memory. When the row names
        another instance, the session is looked up on the host that publishes
        now: the same session there moves the row (B10); a session the host does
        not have is refused before anything is sent.
        """
        bound = self._row_instance(sid)
        if not bound or bound == inst.server_id:
            return
        try:
            one = self.session(sid, instance=inst)
        except SessionHostRefused:
            raise _refuse("call", ifc.CHECK_REFUSED,
                          f"the session's row names instance {bound!r} and the "
                          f"host publishes {inst.server_id!r}, and the host does "
                          f"not have that session; nothing was sent") from None
        if one.session_id != sid:
            raise _refuse("call", ifc.CHECK_REFUSED,
                          "the host answered with another session")
        self.conn.execute("UPDATE sessions SET host_instance_id=? WHERE sid=?",
                          (inst.server_id, sid))
        self.conn.commit()

    def _headers(self, inst, bearer=None):
        token = inst.token
        if not isinstance(token, str) or not TOKEN_SHAPE.match(token):
            raise _refuse("call", ifc.CHECK_REFUSED,
                          "the host's token is not a token shape; nothing was "
                          "sent")
        if bearer is not None:
            try:
                same = hmac.compare_digest(str(bearer), token)
            except (TypeError, UnicodeError, ValueError):
                same = False
            if not same:
                raise _refuse("call", ifc.CHECK_REFUSED,
                              "the bearer given is not the host's; nothing was "
                              "sent")
        try:
            return {"Content-Type": "application/json",
                    "Authorization": "Bearer " + token}
        except (UnicodeError, ValueError):
            raise _refuse("call", ifc.CHECK_REFUSED,
                          "the host's token cannot be a header; nothing was "
                          "sent") from None

    def _page(self, kind, payload):
        if self.rehearsal:
            return
        if self.pages is not None:
            self.pages(kind, payload)

    # -- the one call -----------------------------------------------------
    def _call(self, name, inst, body=None, *, sid=None, prompt_id=None,
              agent=None, query=None, bearer=None):
        row = CALLS.get(name)
        if row is None:
            raise _refuse(name, ifc.REQUEST_INVALID, "not a call of the table")
        if self.rehearsal and name in WRITE_CALLS:
            raise _refuse(name, ifc.POLICY_REFUSED,
                          "the first tick on a copy is a rehearsal: no session "
                          "is started, woken or closed")
        if body is not None:
            schema = row.get("body") or {}
            for key in schema.get("required") or ():
                if key not in body:
                    raise _refuse(name, ifc.ARGUMENT_MISSING,
                                  f"no {key} in the body")
            allowed = set((schema.get("properties") or {}))
            unknown = sorted(set(body) - allowed)
            if unknown:
                raise _refuse(name, ifc.REQUEST_INVALID,
                              f"the host's {name} takes no {unknown}")
        target = row["path"].format(
            session_id=quote(str(sid), safe="") if sid else "",
            prompt_id=quote(str(prompt_id), safe="") if prompt_id else "",
            agent_id=quote(str(agent or DEFAULT_AGENT), safe=""))
        self._known_version(inst, name)
        given = dict(query or {})
        known = row.get("query") or {}
        for key, value in given.items():
            if key not in known:
                raise _refuse(name, ifc.REQUEST_INVALID,
                              f"the host's {name} takes no query {key!r}")
            problems = host_api_table.check(known[key], value,
                                            f"{name}.{key}")
            if problems:
                raise _refuse(name, ifc.REQUEST_INVALID,
                              "; ".join(problems[:3]))
        if given:
            pairs = []
            for key, value in given.items():
                if value is True:
                    text_value = "true"
                elif value is False:
                    text_value = "false"
                else:
                    text_value = str(value)
                pairs.append(quote(str(key), safe="") + "=" +
                             quote(text_value, safe=""))
            target += "?" + "&".join(pairs)
        headers = self._headers(inst, bearer)
        answer = self.transport(inst, row["method"], target, body, headers)
        if answer.status == -1:
            self._page("host_unreachable", {"call": name,
                                            "detail": "connection refused"})
            raise _refuse(name, ifc.ADAPTER_REFUSED,
                          "the connection was refused before a byte was sent",
                          status=-1)
        if answer.status == 0:
            self._page("host_unreachable", {"call": name,
                                            "detail": "no answer"})
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          "the host gave no answer: the outcome is unknown",
                          status=0)
        if answer.status in (401, 403):
            raise _refuse(name, ifc.CHECK_REFUSED, "the host refused the bearer",
                          status=answer.status)
        if answer.status == 404 and not answer.body:
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          "a 404 that is not the host's envelope: the outcome "
                          "is unknown", status=404)
        if answer.status < 0 or answer.status >= 500:
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          f"the host answered {answer.status}",
                          status=answer.status)
        envelope = answer.body
        if not envelope or any(key not in envelope for key in ENVELOPE):
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          "the answer is not the host's envelope; the outcome "
                          "is unknown", status=answer.status)
        code = envelope.get("code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          "the answer's code is not a number; the outcome is "
                          "unknown", status=answer.status)
        if code != OK_CODE:
            raise _refuse(name, self._code_of(code), self._msg_of(envelope, code),
                          status=answer.status, host_code=code)
        data = envelope.get("data")
        if not isinstance(data, dict):
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          "the answer's data is not an object; the outcome is "
                          "unknown", status=answer.status)
        return data

    @staticmethod
    def _code_of(code):
        if code == 40927:               # ErrorPromptIdConflict: it is there
            return ifc.DUPLICATE_EVENT
        if code in AUTH_CODES or 40100 <= code < 40200:
            return ifc.CHECK_REFUSED
        if code in NOT_FOUND_CODES or 40400 <= code < 40500:
            return ifc.KEY_LOOKUP_MISSING
        if code >= 50000:
            return ifc.REQUEST_INVALID
        return ifc.REQUEST_INVALID

    @staticmethod
    def _msg_of(envelope, code):
        msg = envelope.get("msg")
        text = msg if isinstance(msg, str) else ""
        safe = "".join(one for one in text[:120]
                       if one.isprintable() and one not in "\r\n")
        return f"the host refused with code {code}" + (f": {safe}" if safe else "")

    # -- reads ------------------------------------------------------------
    def meta(self, instance=None):
        """The host's metadata, and the check that its version is known (V3).

        An app that updated itself at night serves a description this table was
        not made from: one page (`host_version_unknown`, once, not per call),
        reads go on, and every call that changes something refuses.
        """
        inst = self._instance(instance)
        data = self._call("meta", inst)
        version = data.get("server_version")
        if version not in API_VERSIONS:
            self.version_unknown = version
            if self._paged_version != version:
                self._paged_version = version
                self._page("host_version_unknown",
                           {"served": version, "known": list(API_VERSIONS)})
        return data

    def _known_version(self, inst, call):
        """A call that changes something refuses on an unknown host version."""
        if self.version_unknown is None:
            return
        if call in ("create", "prompt", "abort", "cancel", "rename"):
            raise _refuse(call, ifc.CHECK_REFUSED,
                          f"the host serves API {self.version_unknown!r} and "
                          f"this table was made from {list(API_VERSIONS)}; a "
                          f"call that changes something is refused")

    def session(self, sid, *, instance=None):
        sid = _text(sid, "session", "a session")
        inst = self._instance(instance)
        data = self._call("session", inst, sid=sid)
        return self._record(data, sid)

    @staticmethod
    def _record(data, sid=None):
        body = data.get("session") if isinstance(data.get("session"), dict) \
            else data
        got = body.get("id")
        if not isinstance(got, str) or not got:
            raise _refuse("session", ifc.ADAPTER_UNKNOWN,
                          "the answer names no session id")
        if sid is not None and got != sid:
            raise _refuse("session", ifc.ADAPTER_REFUSED,
                          "the answer names another session")
        metadata = body.get("metadata")
        updated = body.get("updated_at")
        workspace = body.get("workspace_id")
        return SessionRecord(
            session_id=got, title=body.get("title") or "",
            activity=body.get("activity") or "",
            metadata=metadata if isinstance(metadata, dict) else {},
            last_turn_outcome=body.get("last_turn_outcome"),
            updated_at=updated if isinstance(updated, (int, float))
            and not isinstance(updated, bool) else None,
            workspace_id=workspace if isinstance(workspace, str)
            and workspace else None,
            cwd=body.get("cwd") if isinstance(body.get("cwd"), str)
            and body.get("cwd") else None)

    def list_sessions(self, *, instance=None, has_prompt=None, archived=None,
                      page_size=100, all_pages=True, limit_pages=200):
        """The listing in token mode: every page, no `page` parameter.

        The host facts (2026-12-24): `page=0` is 40001 and `page=1` is the first
        page, so a count from 0 is never sent; without `page` the answer carries
        `next_page_token` while there is more, and that token is the only page
        cursor used. `archived=false` is the host's default and **hides** the
        archived sessions, so a complete look-up reads both.
        """
        inst = self._instance(instance)
        out, token = [], None
        for _ in range(int(limit_pages)):
            query = {"page_size": int(page_size)}
            if has_prompt is not None:
                query["has_prompt"] = bool(has_prompt)
            if archived is not None:
                # the description types `archived` as a string ("true"/"false")
                query["archived"] = "true" if archived else "false"
            if token:
                query["page_token"] = token
            data = self._call("list", inst, query=query)
            items = data.get("items")
            if not isinstance(items, list):
                raise _refuse("list", ifc.ADAPTER_UNKNOWN,
                              "the listing has no items; the outcome is unknown")
            for one in items:
                if isinstance(one, dict) and isinstance(one.get("id"), str):
                    out.append(self._record(one))
            if not all_pages or not data.get("has_more"):
                return out
            token = data.get("next_page_token")
            if not isinstance(token, str) or not token:
                raise _refuse("list", ifc.ADAPTER_UNKNOWN,
                              "the listing says there is more and gives no "
                              "page token; the look-up is not complete")
        raise _refuse("list", ifc.ADAPTER_UNKNOWN,
                      f"the listing has more than {limit_pages} pages; the "
                      f"look-up is not complete")

    def prompts(self, sid, *, instance=None):
        sid = _text(sid, "prompts", "a session")
        inst = self._instance(instance)
        data = self._call("prompts", inst, sid=sid)
        active = data.get("active")
        queued = data.get("queued")
        if queued is None or not isinstance(queued, list):
            raise _refuse("prompts", ifc.ADAPTER_REFUSED,
                          "the queue is not a list")
        ids = tuple(one.get("prompt_id") for one in queued
                    if isinstance(one, dict) and one.get("prompt_id"))
        return Prompts(active=active if isinstance(active, dict) else None,
                       queued=ids)

    def turns(self, sid, agent=DEFAULT_AGENT, *, instance=None,
              page_size=20):
        sid = _text(sid, "turns", "a session")
        inst = self._instance(instance)
        data = self._call("turns", inst, sid=sid, agent=agent,
                          query={"page_size": int(page_size)})
        turns = data.get("turns")
        if not isinstance(turns, list):
            raise _refuse("turns", ifc.ADAPTER_REFUSED, "the turns are not a "
                                                       "list")
        return turns

    # -- writes -----------------------------------------------------------
    def rename(self, sid, title, *, instance=None):
        title = _text(title, "rename", "a title")
        inst = self._instance(instance)
        data = self._call("rename", inst, body={"title": title}, sid=sid)
        return self._record(data, sid)

    def prompt(self, sid, text, prompt_id, *, instance=None, bearer=None,
               delivery=None, model=None):
        """A prompt, or a steer with `delivery="steer"`.

        A lost reply is looked up by the prompt's own id: nothing is sent again
        while that look-up cannot say, and a second send waits for the host to
        have restarted or SES-1's ten readable minutes.
        """
        sid = _text(sid, "prompt", "a session")
        prompt_id = _text(prompt_id, "prompt", "a prompt id")
        _text(text, "prompt", "a text")
        inst = self._instance(instance)
        try:
            self._guard_row(inst, sid)
        except SessionHostRefused as exc:
            return _outcome("prompt", "not_done", code=exc.code,
                            detail=str(exc.detail), session_id=sid,
                            prompt_id=prompt_id)
        recorded = self._unknown_since(self._prompt_entity(sid, prompt_id))
        if recorded is not None:
            seen = self._prompt_gone(inst, sid, prompt_id)
            if seen is False:
                return _outcome("prompt", "done",
                                detail="the look-up found the prompt; nothing "
                                       "was sent", session_id=sid,
                                prompt_id=prompt_id, holds_slot=True)
            if seen is None or (time.time() - recorded) < self.settle_s:
                return _outcome("prompt", "unknown",
                                detail="the prompt is not settled and SES-1's "
                                       "time has not passed; nothing was sent",
                                session_id=sid, prompt_id=prompt_id,
                                holds_slot=True)
        body = {"content": [{"type": "text", "text": text}]}
        if delivery is not None:
            if delivery not in ("queue", "steer"):
                raise _refuse("prompt", ifc.REQUEST_INVALID,
                              "delivery is queue or steer")
            body["delivery"] = delivery
        if model is not None:
            body["model"] = _text(model, "prompt", "a model")
        started = time.monotonic()
        try:
            data = self._call("prompt", inst, body=body, sid=sid,
                              prompt_id=prompt_id, bearer=bearer)
        except SessionHostRefused as exc:
            if getattr(exc, "host_code", None) == 40927:
                return _outcome("prompt", "done",
                                detail="the host says the prompt id is in use: "
                                       "it landed", session_id=sid,
                                prompt_id=prompt_id, holds_slot=True)
            if exc.code != ifc.ADAPTER_UNKNOWN:
                return _outcome(
                    "prompt", "not_done", code=exc.code, detail=str(exc.detail),
                    host_code=getattr(exc, "host_code", None),
                    session_id=sid, prompt_id=prompt_id)
            self._unknown(self._prompt_entity(sid, prompt_id),
                          session_id=sid, prompt_id=prompt_id)
            return self._settle_prompt(inst, sid, prompt_id, body, bearer,
                                       started, prompt_id)
        accepted = self._accept("prompt", sid, prompt_id, data)
        if accepted.state == "unknown":
            return self._settle_prompt(inst, sid, prompt_id, body, bearer,
                                       started, prompt_id)
        return accepted

    def _accept(self, call, sid, prompt_id, data):
        """What a code-0 prompt answer means (V2).

        `done` when the answer says the prompt was taken: an `accepted_as` of
        turn, steer or queue, or a `status` of running, queued or blocked
        (2.10.2), or `submitted: true` with a status of queued or none (2.11.0).
        `not_done` **only** when the described fields say so without doubt.
        Everything else — `submitted` alone true or false, `aborted: true`, a
        missing field — is `unknown` and goes to the look-up by prompt id.
        `submitted:false` has no described meaning: it stays UNKNOWN, never a
        guess (the step document says so).
        """
        accepted = data.get("accepted_as")
        status = data.get("status")
        submitted = data.get("submitted")
        aborted = data.get("aborted")
        if data.get("prompt_id") not in (None, prompt_id):
            raise _refuse(call, ifc.ADAPTER_REFUSED,
                          "the answer names another prompt")
        if status == "failed":
            return _outcome(call, "not_done", code=ifc.ADAPTER_REFUSED,
                            detail="the host says the prompt failed",
                            session_id=sid, prompt_id=prompt_id, data=data)
        if accepted in ("turn", "steer", "queue"):
            return _outcome(call, "done", detail=f"accepted_as:{accepted}",
                            session_id=sid, prompt_id=prompt_id, data=data)
        if status in ("running", "queued", "blocked"):
            return _outcome(call, "done", detail=f"status:{status}",
                            session_id=sid, prompt_id=prompt_id, data=data)
        if aborted is True:
            return _outcome(call, "unknown",
                            detail="aborted:true goes to the look-up by id",
                            session_id=sid, prompt_id=prompt_id,
                            holds_slot=True, data=data)
        if submitted is True and status in (None, "queued"):
            return _outcome(call, "done",
                            detail="submitted:true" + (f", status:{status}"
                                                       if status else ""),
                            session_id=sid, prompt_id=prompt_id, data=data)
        detail = ("submitted:false has no described meaning"
                  if submitted is False else
                  ("aborted:true" if aborted else
                   "the answer does not say the prompt was taken"))
        return _outcome(call, "unknown", detail=detail, session_id=sid,
                        prompt_id=prompt_id, holds_slot=True, data=data)

    def _settle_prompt(self, inst, sid, prompt_id, body, bearer, started,
                       shown):
        seen = self._prompt_gone(inst, sid, prompt_id)
        if seen is None:
            return _outcome("prompt", "unknown",
                            detail="the prompt could not be looked up; nothing "
                                   "was sent again",
                            session_id=sid, prompt_id=prompt_id, holds_slot=True)
        if seen is False:
            return _outcome("prompt", "done",
                            detail="the lost reply was settled by the look-up: "
                                   "the prompt is on the host",
                            session_id=sid, prompt_id=prompt_id, holds_slot=True)
        since = self._unknown_since(self._prompt_entity(sid, prompt_id))
        elapsed = time.time() - (since if since is not None else time.time())
        restarted = self._restarted(inst, sid)
        if not restarted and elapsed < self.settle_s:
            return _outcome("prompt", "unknown",
                            detail="the prompt is not on the host and the host "
                                   "has not restarted; nothing was sent again",
                            session_id=sid, prompt_id=prompt_id, holds_slot=True)
        try:
            data = self._call("prompt", inst, body=body, sid=sid,
                              prompt_id=prompt_id, bearer=bearer)
        except SessionHostRefused as exc:
            state = "unknown" if exc.code == ifc.ADAPTER_UNKNOWN else "not_done"
            return _outcome("prompt", state, code=exc.code,
                            detail=str(exc.detail),
                            host_code=getattr(exc, "host_code", None),
                            session_id=sid, prompt_id=prompt_id,
                            holds_slot=state == "unknown")
        return self._accept("prompt", sid, prompt_id, data)

    def _prompt_gone(self, inst, sid, prompt_id):
        """True: not on the host. False: on it. None: could not say."""
        try:
            queue = self.prompts(sid, instance=inst)
            if prompt_id in queue.queued or queue.active_id == prompt_id:
                return False
            for turn in self.turns(sid, instance=inst):
                for item in turn.get("items") or ():
                    if prompt_id in (item.get("prompt_ids") or ()):
                        return False
            return True
        except SessionHostRefused:
            return None

    def landed(self, sid, prompt_id, *, instance=None):
        """Did this prompt id land? True, False, or None when the host cannot say.

        The look-up a lost reply already makes (`_prompt_gone`), named as the
        one **read** a wake's intent is settled by (BD-3): the tick asks it
        before it judges any turn of that lane, and "cannot say" is `None`, not
        a guess in either direction.
        """
        sid = _text(sid, "landed", "a session")
        prompt_id = _text(prompt_id, "landed", "a prompt id")
        return self._prompt_gone(self._instance(instance), sid, prompt_id)

    def _restarted(self, inst, sid):
        row = self._row_instance(sid)
        return bool(row) and row != inst.server_id

    def steer(self, sid, text, prompt_id, *, instance=None, bearer=None):
        return self.prompt(sid, text, prompt_id, instance=instance,
                           bearer=bearer, delivery="steer")

    def abort(self, sid, prompt_id, *, instance=None, bearer=None):
        sid = _text(sid, "abort", "a session")
        prompt_id = _text(prompt_id, "abort", "a prompt id")
        inst = self._instance(instance)
        self._guard_row(inst, sid)
        try:
            # 2.11.0 refuses an empty body under a JSON content-type (50001),
            # so the abort carries the empty object the table describes.
            data = self._call("abort", inst, body={}, sid=sid,
                              prompt_id=prompt_id, bearer=bearer)
        except SessionHostRefused as exc:
            if exc.code == ifc.ADAPTER_UNKNOWN:
                return _outcome("abort", "unknown", detail=str(exc.detail),
                                session_id=sid, prompt_id=prompt_id,
                                holds_slot=True)
            return _outcome("abort", "not_done", code=exc.code,
                            detail=str(exc.detail),
                            host_code=getattr(exc, "host_code", None),
                            session_id=sid, prompt_id=prompt_id)
        return _outcome("abort", "done" if data.get("aborted") else "not_done",
                        session_id=sid, prompt_id=prompt_id, data=data)

    def cancel(self, sid, *, instance=None, agent=None, bearer=None):
        sid = _text(sid, "cancel", "a session")
        inst = self._instance(instance)
        self._guard_row(inst, sid)
        # SES-1: the cancel names the agent whose work it ends. The governor reads
        # a session's turns by the row's own agent, or by the host's default when
        # the row records none, so the cancel names that same agent -- a cancel
        # that names none is the whole session's, every agent of it.
        body = {"include_background": True,
                "agent_id": _text(agent or DEFAULT_AGENT, "cancel", "an agent")}
        try:
            data = self._call("cancel", inst, body=body, sid=sid, bearer=bearer)
        except SessionHostRefused as exc:
            if exc.code == ifc.ADAPTER_UNKNOWN:
                return _outcome("cancel", "unknown", detail=str(exc.detail),
                                session_id=sid, holds_slot=True)
            return _outcome("cancel", "not_done", code=exc.code,
                            detail=str(exc.detail),
                            host_code=getattr(exc, "host_code", None),
                            session_id=sid)
        return _outcome("cancel", "done" if data.get("cancelled") else "not_done",
                        session_id=sid, data=data)

    def close(self, sid, *, instance=None):
        """End a session the governor has just made, through the host's own call.

        The host's table has no close or archive route; its `cancel` is the one
        call that ends a session's work. An idle session has nothing to stop and
        the host says so (`cancelled` false): that is this session's end too,
        because the governor never prompts it again and its start intent is
        `not_landed`. A host that cannot answer is `not_closed`, by name, never
        swallowed.
        """
        result = self.cancel(sid, instance=instance)
        data = dict(result.data or {})
        data["cancel"] = result.state
        data["closed"] = result.state in ("done", "not_done") and not result.code
        if data["closed"]:
            return _outcome("close", "done", session_id=sid, data=data)
        if result.state == "unknown":
            return _outcome("close", "unknown", code=result.code,
                            detail=result.detail,
                            host_code=result.host_code, session_id=sid,
                            data=data)
        return _outcome("close", "not_done", code=result.code,
                        detail=result.detail,
                        host_code=result.host_code, session_id=sid, data=data)

    def create(self, lane, title, *, instance=None, model=None, metadata=None,
               workspace_id=None, workspace_root=None):
        inst = self._instance(instance)
        body = {"title": title,
                "metadata": dict(metadata or {}, bvh_lane=lane)}
        if model is not None:
            body["agent_config"] = {"model": _text(model, "create", "a model")}
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        if workspace_root is not None:
            # the host's own call for "create the session in this folder": it
            # names the workspace back, and the folder as the session's cwd
            body["workspace_root"] = _text(workspace_root, "create",
                                           "a workspace root")
        data = self._call("create", inst, body=body)
        return self._record(data)

    # -- one read for a lane's own view (S7a-B) ---------------------------
    def lane_view(self, lane, *, instance=None):
        """H3: one read that answers for a whole lane name, and never raises.

        A session belongs to the lane when **its metadata names the lane, our
        row's session id is it, or its title says so**. `absent` is answered
        only when a complete listing (both archived values) holds none of the
        three **and** the row's session id, read directly, is the host's typed
        "not found". Two different ids are `unknown`, and so is any read that
        could not complete — a caller must never close a lane on it.
        """
        try:
            lane = _text(lane, "lane_view", "a full lane name")
            inst = self._instance(instance)
        except SessionHostRefused as exc:
            return {"state": "unknown", "code": exc.code,
                    "detail": str(exc.detail)}
        title = title_for(lane)
        row = self._row_for_lane(lane)
        row_sid = row.get("sid") if row else None
        try:
            matches = self._lookup_lane(lane, row_sid)
        except SessionHostRefused as exc:
            return {"state": "unknown", "code": exc.code,
                    "detail": str(exc.detail)}
        direct, direct_state = None, None
        if row_sid:
            try:
                direct = self.session(row_sid, instance=inst)
                direct_state = "found"
            except SessionHostRefused as exc:
                direct_state = ("not_found" if exc.code == ifc.KEY_LOOKUP_MISSING
                                else "unknown")
        ids = {one.session_id for one in matches}
        if row_sid:
            ids.add(row_sid)
        if len(ids) > 1:
            return {"state": "unknown", "code": ifc.REQUEST_ID_REUSED,
                    "detail": "the lane's own records name two sessions",
                    "sessions": sorted(ids), "lane": lane, "title": title}
        if matches or direct is not None:
            one = direct if direct is not None else matches[0]
            queue = None
            try:
                queue = self.prompts(one.session_id, instance=inst)
            except SessionHostRefused:
                queue = None
            return {"state": "found", "lane": lane, "title": title,
                    "session_id": one.session_id, "activity": one.activity,
                    "model": None,
                    "has_queue": (None if queue is None else bool(queue.queued)),
                    "slot": self._slot_for(lane, one.session_id)}
        if direct_state == "unknown":
            return {"state": "unknown", "code": ifc.ADAPTER_UNKNOWN,
                    "detail": f"the row's session {row_sid!r} could not be read",
                    "lane": lane, "title": title}
        return {"state": "absent", "lane": lane, "title": title,
                "session_id": row_sid}

    def _row_for_lane(self, lane):
        return lane_session(self.conn, lane)

    # -- the slot and the row ---------------------------------------------
    def _take(self, lane, slot_key, agent, ttl_seconds, lease_id):
        if self.slots is None:
            raise _refuse("bind", ifc.ARGUMENT_MISSING,
                          "no slot gate: a start takes its slot first")
        try:
            return self.slots.take(lane, slot_key, agent, ttl_seconds, lease_id)
        except ifc.InterfaceRefused as exc:
            raise _refuse("bind", exc.code, exc.detail) from None

    def _slot_for(self, lane, slot_key):
        """The slot this session already holds, so an adopt reuses it."""
        leases = getattr(self.slots, "leases", None)
        if leases is None or not slot_key:
            return None
        try:
            held = leases.held_slots(lane)
        except Exception:
            return None
        for one in held:
            if one.session_id == slot_key:
                return one.slot_id
        return None

    def _release(self, slot_id, slot_key):
        if self.slots is None or not slot_id:
            return None
        try:
            return self.slots.release(slot_id, slot_key)
        except ifc.InterfaceRefused as exc:
            raise _refuse("release", exc.code, exc.detail) from None

    def _write_row(self, *, sid, title, lane, instance, parent_sid, lease_id,
                   slot_key, read_back, agent_id=None, previous_sid=None,
                   state="active", bootstrap_line=None):
        """One session row, the one writer a start and the handover share.

        A start passes its held lease; the bootstrap import (`lease_id=None`,
        `state="imported"`, its `bootstrap_line`) writes the same columns the
        same way, so an imported row's lane is the full `sprint/lane` its title
        was made for and its instance is the host read back now. A write made
        inside the importer's own transaction joins it instead of opening one.
        """
        if self.conn is None:
            raise _refuse("bind", ifc.ARGUMENT_MISSING,
                          "no control store to write the row in")
        stamp = self.now()
        joined = self.conn.in_transaction
        try:
            if not joined:
                self.conn.execute("BEGIN IMMEDIATE")
            if lease_id is not None:
                row = self.conn.execute(
                    "SELECT state, scope FROM leases WHERE id=?",
                    (lease_id,)).fetchone()
                if row is None or row["state"] != "held":
                    raise _refuse("bind", ifc.LEASE_NOT_HELD,
                                  f"{lease_id!r} is not a held lease; no row was "
                                  f"written")
                if slot_key is not None and str(row["scope"]).casefold() != \
                        str(slot_key).casefold():
                    raise _refuse("bind", ifc.LEASE_INVALID,
                                  "the lease belongs to another session")
            self.conn.execute(
                "INSERT INTO sessions(sid, name, lane, sprint, "
                "host_instance_id, host_session_id, agent_id, parent_sid, "
                "lease_id, bootstrap_line, imported_at, read_back, state) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, title, lane, None, instance.server_id, sid, agent_id,
                 parent_sid, lease_id, bootstrap_line, stamp, read_back, state))
            if previous_sid is not None:
                self.conn.execute("UPDATE sessions SET state='missing' "
                                  "WHERE sid=?", (previous_sid,))
            if not joined:
                self.conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            if not joined:
                self._rollback()
            raise _refuse("bind", ifc.REQUEST_ID_REUSED,
                          f"{sid!r} already has a row, or its parent has none; "
                          f"nothing was written") from None
        except sqlite3.OperationalError as exc:
            if not joined:
                self._rollback()
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise _refuse("bind", ifc.LOCK_HELD,
                              "the store is busy; nothing was written") from None
            raise
        except BaseException:
            if not joined:
                self._rollback()
            raise

    def _rollback(self):
        try:
            self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def row(self, sid):
        if self.conn is None:
            return None
        found = self.conn.execute("SELECT * FROM sessions WHERE sid=?",
                                  (sid,)).fetchone()
        return None if found is None else dict(found)

    def _by_lease(self, inst, lease_id):
        seen, found = {}, []
        for archived in (False, True):
            for has_prompt in (None, False, True):
                for one in self.list_sessions(instance=inst,
                                              has_prompt=has_prompt,
                                              archived=archived):
                    if one.session_id in seen:
                        continue
                    seen[one.session_id] = True
                    if one.lease_id == lease_id:
                        found.append(one)
        return found

    def _lookup_title(self, title):
        """Every session whose title is exactly `title`, archived or not."""
        seen, found = set(), []
        for archived in (False, True):
            for one in self.list_sessions(archived=archived):
                if one.session_id in seen:
                    continue
                seen.add(one.session_id)
                if one.title == title:
                    found.append(one)
        return found

    def _lookup_lane(self, lane, row_sid=None):
        """H3: the lane's session by metadata lane, the row's id, or the title."""
        title = title_for(lane)
        seen, found = {}, []
        for archived in (False, True):
            for one in self.list_sessions(archived=archived):
                if one.session_id in seen:
                    continue
                seen[one.session_id] = one
                metadata = one.metadata or {}
                if metadata.get("lane") == lane or \
                        metadata.get("bvh_lane") == lane or \
                        one.title == title or \
                        (row_sid is not None and one.session_id == row_sid):
                    found.append(one)
        return found

    # -- create-and-bind --------------------------------------------------
    def bind(self, lane, lease_id, slot_key, *, parent_sid=None,
             parent_title=None, model=None, agent_id=None, instance=None,
             ttl_seconds=None, previous_sid=None, workspace_id=None,
             workspace_root=None):
        """Take the slot, create once, read the name back, write the row.

        Every step of this path is a row of `SLOT_TABLE`, applied by `_SlotStep`:
        the look-up before the slot, the create's known outcomes, the read-back
        that was lost (unknown: the slot is **kept** and the record says so),
        the never-landed create (the record is closed and the slot freed) and
        the refused connection (not_done, freed).
        """
        lane = _text(lane, "bind", "a full lane name")
        lease_id = _text(lease_id, "bind", "a lease id")
        slot_key = _text(slot_key, "bind", "a session key")
        title = title_for(lane, parent_title)
        inst = self._instance(instance)
        def step(state, event, **kw):
            kw.pop("lane", None)
            return _SlotStep(self, lease_id, lane, slot_key,
                             kw.pop("slot_id", None), state, event,
                             agent_id=agent_id, ttl_seconds=ttl_seconds,
                             **kw).run()
        state = "unknown" if self._unknown_since("lease:" + lease_id) \
            is not None else "fresh"
        if state == "unknown":
            return self.reconcile(lease_id, lane=lane, slot_key=slot_key,
                                  instance=inst, parent_sid=parent_sid,
                                  agent_id=agent_id,
                                  previous_sid=previous_sid)
        try:
            known = self._by_lease(inst, lease_id)
        except SessionHostRefused as exc:
            step("fresh", "lookup_failed", detail=exc.code)
            return Binding(lane=lane, lease_id=lease_id, state="unknown",
                           code=exc.code,
                           detail="the look-up failed; nothing is settled",
                           slot_key=slot_key, holds_slot=False)
        if len(known) > 1:
            raise _refuse("bind", ifc.REQUEST_ID_REUSED,
                          f"{len(known)} sessions carry the lease id; none is "
                          f"adopted and the handover names them")
        if known:
            adopted_state, slot_id = step("fresh", "lookup_found",
                                          lane=lane, title=title)
            return self._adopt(known[0], lease_id=lease_id, lane=lane,
                               slot_key=slot_key, slot_id=slot_id,
                               instance=inst, parent_sid=parent_sid,
                               agent_id=agent_id)
        try:
            slot_id = self._slot_for(lane, slot_key)
            slot_id = slot_id or self._take(
                lane, slot_key, agent_id,
                ttl_seconds or self.ttl_seconds, lease_id).slot_id
            started_state, slot_id = step("fresh", "start", slot_id=slot_id,
                                          lane=lane, title=title)
        except SessionHostRefused as exc:
            return Binding(lane=lane, lease_id=lease_id, state="not_done",
                           code=exc.code, detail=str(exc.detail),
                           slot_key=slot_key)
        try:
            created = self.create(lane, title, instance=inst, model=model,
                                  metadata={"lease_id": lease_id,
                                            "lane": lane,
                                            "session_key": slot_key},
                                  workspace_id=workspace_id,
                                  workspace_root=workspace_root)
        except SessionHostRefused as exc:
            if exc.code == ifc.ADAPTER_UNKNOWN or exc.status == 0:
                state, slot_id = step("slot_taken", "create_unknown",
                                      slot_id=slot_id, detail=exc.code)
                return self.reconcile(
                    lease_id, lane=lane, slot_key=slot_key, slot_id=slot_id,
                    instance=inst, parent_sid=parent_sid, agent_id=agent_id,
                    previous_sid=previous_sid)
            if exc.code == ifc.ADAPTER_REFUSED and exc.status == -1:
                step("slot_taken", "create_refused", slot_id=slot_id,
                     detail=exc.code)
                return Binding(lane=lane, lease_id=lease_id, state="not_done",
                               code=exc.code, detail=str(exc.detail),
                               slot_key=slot_key)
            step("slot_taken", "create_refused", slot_id=slot_id,
                 detail=exc.code)
            return Binding(lane=lane, lease_id=lease_id, state="not_done",
                           code=exc.code, detail=str(exc.detail),
                           slot_key=slot_key)
        try:
            name = self.session(created.session_id, instance=inst).title
        except SessionHostRefused as exc:
            # the create landed; the read-back did not: unknown, slot kept
            state, slot_id = step("slot_taken", "create_done_readback_lost",
                                  slot_id=slot_id, sid=created.session_id,
                                  detail=exc.code)
            return Binding(lane=lane, lease_id=lease_id, state="unknown",
                           detail=f"the create landed and its read-back was "
                                  f"lost; the look-up settles it ({exc.detail})",
                           slot_id=slot_id, slot_key=slot_key,
                           session_id=created.session_id,
                           instance_id=inst.server_id, title=title,
                           holds_slot=True)
        if name != title:
            step("slot_taken", "create_refused", slot_id=slot_id,
                 detail="the host named another title")
            return Binding(lane=lane, lease_id=lease_id, state="not_done",
                           code=ifc.ADAPTER_REFUSED,
                           detail=f"the host calls it {name!r}; no row was "
                                  f"written and the handover names it",
                           slot_key=slot_key)
        try:
            self._write_row(sid=created.session_id, title=title, lane=lane,
                            instance=inst, parent_sid=parent_sid,
                            lease_id=lease_id, slot_key=slot_key,
                            read_back=name, agent_id=agent_id,
                            previous_sid=previous_sid)
        except BaseException:
            step("slot_taken", "create_refused", slot_id=slot_id,
                 detail="the row was refused")
            raise
        self._intent(lease_id, "created", sid=created.session_id, title=name)
        return Binding(lane=lane, lease_id=lease_id, state="done",
                       slot_id=slot_id, slot_key=slot_key,
                       session_id=created.session_id,
                       instance_id=inst.server_id, title=title, read_back=name)

    def _adopt(self, one, *, lease_id, lane, slot_key=None, slot_id=None,
               instance=None, parent_sid=None, agent_id=None, waited=False,
               previous_sid=None):
        name = self.session(one.session_id, instance=instance).title
        if slot_id is None and self.slots is not None:
            slot_id = self._slot_for(lane, slot_key)
        if slot_id is None and self.slots is not None:
            try:                        # an adopted start is inside the cap too
                slot_id = self.slots.take(lane, slot_key or one.session_id,
                                          agent_id,
                                          self.ttl_seconds,
                                          lease_id).slot_id
            except ifc.InterfaceRefused as exc:
                return Binding(lane=lane, lease_id=lease_id, state="not_done",
                               code=exc.code, detail=str(exc.detail),
                               slot_key=slot_key, session_id=one.session_id,
                               title=name)
        existing = self.row(one.session_id)
        if existing is not None:
            if existing.get("lease_id") != lease_id:
                raise _refuse("reconcile", ifc.REQUEST_ID_REUSED,
                              f"{one.session_id!r} has a row with another lease")
            if existing.get("host_instance_id") != instance.server_id:
                self.conn.execute(
                    "UPDATE sessions SET host_instance_id=? WHERE sid=?",
                    (instance.server_id, one.session_id))
                self.conn.commit()
            return Binding(lane=lane, lease_id=lease_id, state="done",
                           slot_id=slot_id, slot_key=slot_key,
                           session_id=one.session_id,
                           instance_id=instance.server_id, title=name,
                           read_back=existing.get("read_back"),
                           reconciled=True, waited=waited)
        self._write_row(sid=one.session_id, title=name, lane=lane,
                        instance=instance, parent_sid=parent_sid,
                        lease_id=lease_id, slot_key=slot_key, read_back=name,
                        agent_id=agent_id, previous_sid=previous_sid)
        return Binding(lane=lane, lease_id=lease_id, state="done",
                       slot_id=slot_id, slot_key=slot_key,
                       session_id=one.session_id, instance_id=instance.server_id,
                       title=name, read_back=name, reconciled=True,
                       waited=waited)

    def reconcile(self, lease_id, *, lane=None, slot_key=None, slot_id=None,
                  instance=None, parent_sid=None, agent_id=None,
                  previous_sid=None, wait=True):
        """Adopt the session whose metadata carries the lease id.

        One look-up, the stated wait, one more: a session that lands late is
        adopted and never created twice. Neither look-up finding it is
        `unknown` (not `not_done`): the create may have landed and the listing
        may be behind, so the slot stays held.
        """
        lease_id = _text(lease_id, "reconcile", "a lease id")
        inst = self._instance(instance)
        try:
            found = self._by_lease(inst, lease_id)
        except SessionHostRefused as exc:
            self._unknown("lease:" + lease_id, lane=lane, detail=exc.code)
            return Binding(lane=lane, lease_id=lease_id, state="unknown",
                           code=exc.code,
                           detail="the look-up failed; nothing is settled",
                           slot_id=slot_id, slot_key=slot_key,
                           holds_slot=bool(slot_id))
        waited = False
        if not found and wait:
            self.wait(RECONCILE_WAIT_S)
            waited = True
            found = self._by_lease(inst, lease_id)
        if len(found) > 1:
            raise _refuse("reconcile", ifc.REQUEST_ID_REUSED,
                          f"{len(found)} sessions carry the lease id; none is "
                          f"adopted and the handover names them")
        if not found:
            since = self._unknown_since("lease:" + lease_id)
            if since is None:
                self._unknown("lease:" + lease_id, lane=lane)
                since = time.time()
            settled = (time.time() - since) >= self.settle_s
            if settled:
                state, slot_id = _SlotStep(
                    self, lease_id, lane, slot_key, slot_id, "unknown",
                    "never_landed_after_settle").run()
                return Binding(lane=lane, lease_id=lease_id, state="not_done",
                               code=ifc.ADAPTER_UNKNOWN,
                               detail="no session carries the lease id after "
                                      "the wait and SES-1's time has passed; it "
                                      "did not land, its record is closed and "
                                      "its slot freed, so it may be sent again",
                               slot_key=slot_key, waited=waited, holds_slot=False)
            state, slot_id = _SlotStep(
                self, lease_id, lane, slot_key, slot_id, "unknown",
                "lookup_failed").run()
            self._page("create_unresolved", {"lease_id": lease_id, "lane": lane})
            return Binding(lane=lane, lease_id=lease_id, state="unknown",
                           detail="no session carries the lease id yet",
                           slot_id=slot_id, slot_key=slot_key, waited=waited,
                           holds_slot=bool(slot_id))
        return self._adopt(found[0], lease_id=lease_id, lane=lane,
                           slot_key=slot_key, slot_id=slot_id, instance=inst,
                           parent_sid=parent_sid, agent_id=agent_id,
                           waited=waited, previous_sid=previous_sid)

    def ensure(self, row, lease_id, *, instance=None, slot_key=None,
               parent_title=None, model=None):
        """The session a row names is on the host; a deleted idle one is made
        again under the lease the caller names, and the old row reads missing."""
        if not isinstance(row, dict) or not row.get("sid"):
            raise _refuse("ensure", ifc.REQUEST_INVALID, "no row to ensure")
        sid = row["sid"]
        inst = self._instance(instance)
        try:
            one = self.session(sid, instance=inst)
            if row.get("host_instance_id") != inst.server_id:
                self.conn.execute(
                    "UPDATE sessions SET host_instance_id=? WHERE sid=?",
                    (inst.server_id, sid))
                self.conn.commit()
            return Binding(lane=row.get("lane"), lease_id=lease_id, state="done",
                           session_id=sid, instance_id=inst.server_id,
                           title=one.title, read_back=one.title)
        except SessionHostRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise
        return replace(self.bind(
            row.get("lane") or "", lease_id,
            slot_key or self._scope_of(lease_id) or sid,
            parent_sid=row.get("parent_sid"), parent_title=parent_title,
            model=model, instance=inst, previous_sid=sid), recreated=True)

    def _scope_of(self, lease_id):
        if self.conn is None:
            return None
        row = self.conn.execute("SELECT scope FROM leases WHERE id=?",
                                (lease_id,)).fetchone()
        return None if row is None else row["scope"]

    # -- the bootstrap file -----------------------------------------------
    def _bootstrap_parent(self, title):
        """Every row whose name is `title`, as `(sid, lane)`: the caller counts."""
        return [(row["sid"], row["lane"]) for row in self.conn.execute(
            "SELECT sid, lane FROM sessions WHERE name=?", (title,)).fetchall()]

    def _parent_by_id(self, sid, title, earlier):
        """The row `sid` names, when its own name is `title`: `(found, why)`."""
        found = earlier.get(sid)
        if found is not None:
            name, lane = found
        else:
            row = self.conn.execute(
                "SELECT name, lane FROM sessions WHERE sid=?",
                (sid,)).fetchone()
            if row is None:
                return None, ("the parent id %r is neither in the table nor an "
                              "earlier line of the list" % (sid,))
            name, lane = row["name"], row["lane"]
        if name != title:
            return None, "the parent id %r names %r, not %r" % (sid, name,
                                                                title)
        return (sid, lane), None

    def bootstrap(self, entries, instance=None, *, roots=None):
        """Import the whole list through the start's own writer, then reconcile.

        Every entry is checked here, one at a time, and its row is written by
        `_write_row` — the writer a start uses — with the lane its title was
        made for (`sprint/lane`, from `session_import.lane_of_title`), the
        parent the line names or the list/table holds, and the instance read
        back now. So an imported row is the row a start would have written, and
        a reader of the table (a stop by lane, a wake, an incident) finds it.

        A bad entry is named and stops only itself: a name the maker could not
        have made, a missing id, an id listed twice, a number that is not a line
        number, a row already imported with other data, a child whose parent is
        absent or ambiguous (the line may name the parent's id, which resolves
        a name siblings share), a session the host does not have, and one whose
        own title is not the name exactly (a title-less session is never taken).
        A row already imported with the same data is skipped, so a second pass
        over a list whose rows landed writes nothing twice.

        With `roots`, a session is taken only when the host shows it in one of
        those folders, and only such a session can be a stray of ours; without
        them (a direct caller) no folder check runs, and the reconciliation
        names every lane-shaped host session in neither list.

        The reconciliation reads the host's listing at **both** archived values
        (the host hides archived sessions by default), sees every id the file
        names — a line refused for another reason included — and names a host
        session the naming rule makes that is in neither the file nor the table.
        """
        if self.conn is None:
            raise _refuse("bootstrap", ifc.ARGUMENT_MISSING,
                          "no control store to import the file into")
        entries = list(entries or ())
        inst = self._instance(instance)
        rejected, unreadable, wanted, listed, seen = [], [], [], set(), set()
        cache, planned, planned_by_id = {}, {}, {}
        for entry in entries:
            if not isinstance(entry, dict):
                rejected.append({"name": None, "host_session_id": None,
                                 "why": "an entry is an object, not %r"
                                        % (type(entry).__name__,)})
                continue
            name = entry.get("name")
            host_id = entry.get("host_session_id")
            if isinstance(host_id, str) and host_id.strip():
                # every id the file names, whatever becomes of its line: a row
                # whose id is here and whose session the host lacks reads "the
                # file but not the host", not "neither"
                listed.add(host_id)
            try:
                lane, parent_title = session_import.lane_of_title(name)
            except ValueError as exc:
                rejected.append({"name": name,
                                 "host_session_id": entry.get("host_session_id"),
                                 "why": str(exc)})
                continue
            if not (isinstance(host_id, str) and host_id.strip()):
                rejected.append({"name": name, "host_session_id": host_id,
                                 "why": "no host_session_id"})
                continue
            if host_id in seen:
                rejected.append({"name": name, "host_session_id": host_id,
                                 "why": "the id is listed twice; nothing was "
                                        "written for this line"})
                continue
            seen.add(host_id)
            line = entry.get("bootstrap_line")
            if line is not None and (isinstance(line, bool)
                                     or not isinstance(line, int)
                                     or not 1 <= line <= LINE_LIMIT):
                rejected.append({"name": name, "host_session_id": host_id,
                                 "why": "bootstrap_line is a line number, not "
                                        "%r" % (line,)})
                continue
            row = self.conn.execute(
                "SELECT name, bootstrap_line FROM sessions WHERE sid=?",
                (host_id,)).fetchone()
            if row is not None and not (row["name"] == name
                                        and row["bootstrap_line"] == line):
                rejected.append({"name": name, "host_session_id": host_id,
                                 "why": f"{host_id} is already imported with "
                                        f"other data"})
                continue
            parent_sid = None
            if parent_title is not None:
                claim, why = _parent_claim(entry)
                if claim is not None:
                    found, why = self._parent_by_id(claim, parent_title,
                                                    planned_by_id)
                    if found is None:
                        rejected.append({"name": name,
                                         "host_session_id": host_id,
                                         "why": "a child session needs its "
                                                "parent %r: %s"
                                                % (parent_title, why)})
                        continue
                    parent_sid, parent_lane = found
                    lane = parent_lane or lane
                else:
                    if why is not None:
                        rejected.append({"name": name,
                                         "host_session_id": host_id,
                                         "why": "a child session needs its "
                                                "parent %r: %s"
                                                % (parent_title, why)})
                        continue
                    fits = {}
                    for sid, found_lane in self._bootstrap_parent(parent_title):
                        fits.setdefault(sid, found_lane)
                    for sid, found_lane in planned.get(parent_title) or ():
                        fits.setdefault(sid, found_lane)
                    if len(fits) != 1:
                        rejected.append(
                            {"name": name, "host_session_id": host_id,
                             "why": "a child session needs its parent %r: %s"
                                    % (parent_title,
                                       "no session holds it"
                                       if not fits else
                                       "%d sessions share it; name its id"
                                       % (len(fits),))})
                        continue
                    (parent_sid, parent_lane), = fits.items()
                    lane = parent_lane or lane
            try:
                one = self.session(host_id, instance=inst)
            except SessionHostRefused as exc:
                if exc.code != ifc.KEY_LOOKUP_MISSING:
                    raise
                unreadable.append({"host_session_id": host_id, "name": name,
                                   "why": "the host does not have this session"})
                continue
            cache[host_id] = one
            if not one.title:
                unreadable.append({"host_session_id": host_id, "name": name,
                                   "why": "the host gives it no title; a "
                                          "session is taken only by its own "
                                          "title"})
                continue
            if one.title != name:
                unreadable.append({"host_session_id": host_id, "name": name,
                                   "why": f"the host calls it {one.title!r}"})
                continue
            if roots is not None:
                cwd = getattr(one, "cwd", None)
                if not cwd:
                    unreadable.append(
                        {"host_session_id": host_id, "name": name,
                         "why": "the host names no folder for it; a session "
                                "outside this workspace is not taken"})
                    continue
                if not session_import.within(cwd, roots):
                    unreadable.append(
                        {"host_session_id": host_id, "name": name,
                         "why": "the host shows it in %r, not this workspace"
                                % (str(cwd)[:120],)})
                    continue
            wanted.append(dict(entry, _lane=lane, _parent_sid=parent_sid))
            planned.setdefault(name, []).append((host_id, lane))
            planned_by_id[host_id] = (name, lane)

        def reader(host_id):
            return {"session_id": host_id, "name": cache[host_id].title}

        def writer(conn, entry, name, host_id, read_back):
            self._write_row(sid=host_id, title=name, lane=entry["_lane"],
                            instance=inst, parent_sid=entry["_parent_sid"],
                            lease_id=None, slot_key=None, read_back=read_back,
                            state="imported",
                            bootstrap_line=entry.get("bootstrap_line"))

        imported = session_import.import_bootstrap(self.conn, wanted, reader,
                                                   writer=writer)
        file_ids = sorted(listed)
        listing = {}
        for archived in (False, True):
            for has_prompt in (False, True):
                for one in self.list_sessions(instance=inst,
                                              has_prompt=has_prompt,
                                              archived=archived):
                    listing[one.session_id] = one
        table = {}
        for row in self.conn.execute(
                "SELECT sid, name, lease_id FROM sessions").fetchall():
            table[row["sid"]] = dict(row)
        named = []
        for sid, row in sorted(table.items()):
            if sid in listing:
                continue
            where = ("neither the file nor the host" if sid not in file_ids
                     else "the file but not the host")
            named.append({"session_id": sid, "name": row.get("name"),
                          "where": where})
        for sid, one in sorted(listing.items()):
            if sid in table or sid in file_ids:
                continue
            if session_import.check_name(one.title) is not None:
                # a session the naming rule does not make is no lane's: it is
                # named by its own ledger (`lane_view`), never as a stray here
                continue
            if roots is not None and not session_import.within(
                    getattr(one, "cwd", None), roots):
                # another project's session on the shared host is not a stray
                # of this one
                continue
            named.append({"session_id": sid, "name": one.title,
                          "where": "the host but neither the file nor the "
                                   "table",
                          "lease_id": one.lease_id})
        return {"imported": imported["imported"],
                "skipped": imported["skipped"],
                "unreadable": unreadable + imported["unreadable"],
                "rejected": rejected,
                "named": named,
                "instance": inst.server_id,
                "counts": {"file": len(entries), "table": len(table),
                           "host": len(listing)}}

    # -- a wake is a start too --------------------------------------------
    def wake(self, sid, text, prompt_id, *, lane, slot_key, lease_id,
             instance=None, bearer=None, model=None):
        """A wake looks itself up first, then takes a slot, then prompts.

        H6: the look-up comes before the slot (a wake on a prompt that already
        landed takes no slot at all), an own held slot is reused rather than
        refused `lease_held` against oneself, and an unknown outcome keeps the
        slot.
        """
        sid = _text(sid, "wake", "a session")
        prompt_id = _text(prompt_id, "wake", "a prompt id")
        inst = self._instance(instance)
        recorded = self._unknown_since(self._prompt_entity(sid, prompt_id))
        if recorded is not None:
            seen = self._prompt_gone(inst, sid, prompt_id)
            if seen is False:
                return _outcome("wake", "done",
                                detail="the look-up found the prompt; nothing "
                                       "was sent", session_id=sid,
                                prompt_id=prompt_id, holds_slot=False)
            if seen is None or (time.time() - recorded) < self.settle_s:
                return _outcome("wake", "unknown",
                                detail="the prompt is not settled and SES-1's "
                                       "time has not passed; nothing was sent",
                                session_id=sid, prompt_id=prompt_id,
                                holds_slot=True)
        slot_id = self._slot_for(lane, slot_key)
        if slot_id is None:
            slot = self._take(lane, slot_key, None, self.ttl_seconds, lease_id)
            slot_id = slot.slot_id
        sent = self.prompt(sid, text, prompt_id, instance=inst, bearer=bearer,
                           model=model)
        if sent.not_done:
            self._release(slot_id, slot_key)
            return replace(sent, slot_id=None, slot_key=None, holds_slot=False)
        return replace(sent, slot_id=slot_id, slot_key=slot_key,
                       holds_slot=True)

    def release(self, binding):
        """Give the slot back, once; a binding whose outcome is unknown keeps it."""
        if not isinstance(binding, Binding) or not binding.slot_id:
            raise _refuse("release", ifc.ARGUMENT_MISSING, "no slot to release")
        self._release(binding.slot_id, binding.slot_key)
        return _outcome("release", "done", slot_id=binding.slot_id,
                        slot_key=binding.slot_key, session_id=binding.session_id)
