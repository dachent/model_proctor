#!/usr/bin/env python3
"""session_host — the one adapter to the Kimi Code host's session API (SES-1).

The host's own files under `~/.kimi-code/server/instances/` name it
(`host_instances.py`); this module speaks to it. The endpoints below are the
contract of record — S3's receipt shapes it, the fake host in
`tests/fake_host.py` implements the same table, and a contract test fails when
either side changes a shape:

| call | method and path | body it must carry | answer it must carry |
|---|---|---|---|
| `status` | GET `/status` | — | `instance_id`, `version` |
| `list` | GET `/sessions` | — | `sessions` |
| `create` | POST `/sessions` | `title`, `metadata` | `session_id`, `title` |
| `read` | GET `/sessions/{sid}` | — | `session_id`, `title`, `state` |
| `rename` | POST `/sessions/{sid}/profile` | `title` | `session_id`, `title` |
| `prompt` | POST `/sessions/{sid}/prompts` | `prompt_id`, `text` | `prompt_id`, `accepted` |
| `steer` | POST `/sessions/{sid}/steers` | `prompt_id`, `text` | `prompt_id`, `accepted` |
| `abort` | DELETE `/sessions/{sid}/prompts/{prompt_id}` | — | `prompt_id`, `aborted` |
| `cancel` | POST `/sessions/{sid}/cancel` | — | `session_id`, `cancelled` |
| `activity` | GET `/sessions/{sid}/activity` | — | `activity`, `turn`, `queued` |
| `turns` | GET `/sessions/{sid}/turns` | — | `turns` |

**A session is created once.** The lease id goes into the new session's
metadata, so a lost create reply (or a governor stop between the create and its
row) is reconciled by looking that lease id up in the host's own list after a
stated wait — never by creating a second session. Two sessions carrying one
lease id are refused, not adopted.

**Nothing is sent before the guards pass.** An instance that is not running, a
session bound to an instance the host has since replaced, or a bearer that is
not the instance's own refuses before the request is built, so a stale instance
or a wrong bearer sends nothing. The bearer is read from the instance file at
call time, used in one header and never stored: no row, message, refusal or
receipt of this module can carry it.

**The name is read back.** `bind` writes its row only after the host's own read
returns the title, and the row's `read_back` is that answer — never "name not
checked". A child's name is `">> "` plus its parent's (`session_import.NAME_PREFIX`,
the one prefix), and any other form is refused.

Python 3.10, standard library only. The tests drive a fake host; no test calls a
real one, and this module never starts or stops a host.
"""
import hmac
import json
import sqlite3
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parents[1] / "core"
for _path in (str(_HERE), str(_CORE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import grant_register  # noqa: E402
import host_instances  # noqa: E402
import interfaces as ifc  # noqa: E402
import session_import  # noqa: E402

INTERFACE = "session_host"
#: The one refusal class a caller catches; the instance reader raises it too.
SessionHostRefused = host_instances.HostRefused
Instance = host_instances.Instance
NAME_PREFIX = session_import.NAME_PREFIX
#: How long a lost create reply is given before the look-up is called empty.
RECONCILE_WAIT_S = 30.0
#: A session lease and its slot: long enough for one lane's work, short enough
#: that a governor killed without a release holds nothing overnight.
DEFAULT_TTL_S = 4 * 60 * 60
ACTIVITIES = ("idle", "busy", "unreadable")

#: call -> (method, path, body keys it must carry, answer keys it must carry)
ENDPOINTS = {
    "status": ("GET", "/status", (), ("instance_id", "version")),
    "list": ("GET", "/sessions", (), ("sessions",)),
    "create": ("POST", "/sessions", ("title", "metadata"),
               ("session_id", "title")),
    "read": ("GET", "/sessions/{sid}", (), ("session_id", "title", "state")),
    "rename": ("POST", "/sessions/{sid}/profile", ("title",),
               ("session_id", "title")),
    "prompt": ("POST", "/sessions/{sid}/prompts", ("prompt_id", "text"),
               ("prompt_id", "accepted")),
    "steer": ("POST", "/sessions/{sid}/steers", ("prompt_id", "text"),
              ("prompt_id", "accepted")),
    "abort": ("DELETE", "/sessions/{sid}/prompts/{prompt_id}", (),
              ("prompt_id", "aborted")),
    "cancel": ("POST", "/sessions/{sid}/cancel", (),
               ("session_id", "cancelled")),
    "activity": ("GET", "/sessions/{sid}/activity", (),
                 ("activity", "turn", "queued")),
    "turns": ("GET", "/sessions/{sid}/turns", (), ("turns",)),
}


class _Answer:
    """What one request came back with: a status and a parsed body."""

    __slots__ = ("status", "body")

    def __init__(self, status, body=None):
        self.status = int(status)
        self.body = body if isinstance(body, dict) else {}

    def __repr__(self):
        return f"Answer(status={self.status}, keys={sorted(self.body)})"


@dataclass(frozen=True)
class HostSession:
    session_id: str
    title: str
    state: str = ""
    metadata: dict = None

    @property
    def lease_id(self):
        return (self.metadata or {}).get("lease_id")


@dataclass(frozen=True)
class Activity:
    """The host's own answer about one session (AC18 reads it, P2)."""

    activity: str
    turn: dict = None
    queued: tuple = ()

    @property
    def idle(self):
        return self.activity == "idle" and not self.queued and not self.turn


@dataclass(frozen=True)
class Prompt:
    prompt_id: str
    sends: int
    state: str
    resent: bool = False


@dataclass(frozen=True)
class Binding:
    """What one start recorded. `unresolved` withholds completion (AC15)."""

    ok: bool
    code: str = None
    detail: str = None
    slot_id: str = None
    slot_key: str = None
    session_id: str = None
    instance_id: str = None
    title: str = None
    read_back: str = None
    reconciled: bool = False
    unresolved: bool = False
    recreated: bool = False
    already: bool = False
    waited: bool = False


def child_name(parent_name):
    """`">> s1/lane"` -> `">> >> s1/lane"`: the one prefix rule (AC13)."""
    if not isinstance(parent_name, str) or not parent_name.strip():
        raise SessionHostRefused("child_name", ifc.ARGUMENT_MISSING,
                                 "no parent name")
    return NAME_PREFIX + parent_name


def _text(value, call, what):
    if not isinstance(value, str) or not value.strip():
        raise SessionHostRefused(call, ifc.ARGUMENT_MISSING, f"no {what}")
    return value


def _refuse(call, code, detail=None, status=None):
    refused = SessionHostRefused(call, code, detail, interface=INTERFACE)
    refused.status = status
    return refused


class HTTPTransport:
    """The shipped transport: loopback HTTP to the instance's port.

    Every failure to get an answer is status 0 (no answer) and an answer that
    is not JSON is status -1; the adapter turns both into a refusal and never
    into a retry of its own.
    """

    def __init__(self, timeout=20.0):
        self.timeout = float(timeout)

    def __call__(self, instance, method, path, body, headers):
        import http.client
        payload = None if body is None else json.dumps(body)
        connection = http.client.HTTPConnection("127.0.0.1", instance.port,
                                                timeout=self.timeout)
        try:
            connection.request(method, path, payload, headers)
            answer = connection.getresponse()
            raw = answer.read()
            status = answer.status
        except (OSError, http.client.HTTPException):
            return _Answer(0)
        finally:
            connection.close()
        if not raw:
            return _Answer(status)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError):
            return _Answer(-1)
        return _Answer(status, parsed if isinstance(parsed, dict) else {})


class SlotGate:
    """The default slot: the store's own row, without a cap.

    The dynamic cap is `packages/arguspilot/gov/caps.py`'s (P2): it decides,
    then takes the slot through the same `LeaseStore`. A test injects its own
    gate with one slot and shows that only one of two racers starts.
    """

    def __init__(self, leases):
        self.leases = leases

    def take(self, lane, session_id, agent, ttl_seconds, lease_id=None):
        return self.leases.acquire_slot(lane, session_id, agent, ttl_seconds,
                                        lease_id)

    def release(self, slot_id, session_id):
        return self.leases.release_slot(slot_id, session_id)


class SessionHost:
    """The adapter: instances, create-and-bind, prompts, steers, activity, stop.

    `instances` is a reader with `read()`, `alive(instance)` and `find(id)`
    (`host_instances.HostInstances`; a test may pass a fixed one). `transport`
    is `(instance, method, path, body, headers) -> Answer`. `conn` is the open
    `control.db`; `slots` is the slot gate; `pages` is `(kind, payload) -> None`
    (P1's `gov/pages.py` is the production one, and a test records its calls).
    `wait` is the stated wait a lost create reply is given, injectable so a
    test never sleeps for it.
    """

    def __init__(self, instances, transport=None, *, conn=None, slots=None,
                 pages=None, wait=None, now=None, ttl_seconds=DEFAULT_TTL_S):
        self.instances = instances
        self.transport = transport or HTTPTransport()
        self.conn = conn
        self.slots = slots
        self.pages = pages
        self.wait = wait or time.sleep
        self.now = now or grant_register.utc_now
        self.ttl_seconds = ttl_seconds
        self._bound = None          # (instance_id, created_at), after a bind

    # -- the guards -------------------------------------------------------
    def bound_to(self):
        """The instance the last bind recorded, masked; None before one."""
        return None if self._bound is None else {"instance_id": self._bound[0]}

    def rebind(self, instance=None):
        """Read the instance again after an outage, and accept the new one.

        The host is read, not remembered: AC19's prompt after the outage goes
        to the instance the host publishes now, and the object a caller kept
        from before is refused.
        """
        inst = instance if instance is not None else self.instances.read()
        if not self.instances.alive(inst):
            raise self._unreachable("rebind", inst)
        self._bound = (inst.instance_id, inst.created_at)
        return inst.masked()

    def _unreachable(self, call, instance=None):
        detail = ("the host instance is not running"
                  if instance is not None else "the host is unreachable")
        if self.pages is not None:
            self.pages("host_unreachable", {"call": call, "detail": detail})
        return _refuse(call, ifc.ADAPTER_UNKNOWN, detail)

    def _instance(self, injected=None, sid=None):
        if injected is not None:
            if not self.instances.alive(injected):
                raise self._unreachable("call", injected)
            try:
                current = self.instances.read()
            except SessionHostRefused:
                raise self._unreachable("call") from None
            if current.instance_id != injected.instance_id:
                raise _refuse(
                    "call", ifc.CHECK_REFUSED,
                    f"{injected.instance_id!r} is not the instance the host "
                    f"publishes ({current.instance_id!r}); nothing was sent")
            inst = injected
        else:
            try:
                inst = self.instances.read()
            except SessionHostRefused as exc:
                if exc.code == ifc.ADAPTER_UNKNOWN:
                    raise self._unreachable("call") from None
                raise
        if sid is not None and self._bound is not None \
                and inst.instance_id != self._bound[0]:
            raise _refuse(
                "call", ifc.CHECK_REFUSED,
                f"the session was bound to instance {self._bound[0]!r} and the "
                f"host publishes {inst.instance_id!r}; nothing was sent")
        return inst

    def _headers(self, inst):
        if not inst.token:
            raise _refuse("call", ifc.CHECK_REFUSED,
                          "the instance publishes no bearer; nothing was sent")
        return {"Content-Type": "application/json",
                "Authorization": "Bearer " + inst.token}

    # -- the one call -----------------------------------------------------
    def _call(self, name, inst, body=None, sid=None, bearer=None, **path):
        method, template, body_keys, answer_keys = ENDPOINTS[name]
        for key in body_keys:
            if body is None or key not in body:
                raise _refuse(name, ifc.ARGUMENT_MISSING, f"no {key}")
        if bearer is not None and not hmac.compare_digest(str(bearer),
                                                          str(inst.token)):
            raise _refuse(name, ifc.CHECK_REFUSED,
                          "the bearer given is not this instance's; nothing "
                          "was sent")
        target = template.format(sid=sid, **path)
        headers = self._headers(inst)
        answer = self.transport(inst, method, target, body, headers)
        status = answer.status
        if status == 0:
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          "the host gave no answer", status=status)
        if status in (401, 403):
            raise _refuse(name, ifc.CHECK_REFUSED,
                          "the host refused the bearer", status=status)
        if status == 404:
            raise _refuse(name, ifc.KEY_LOOKUP_MISSING,
                          "the host does not have it", status=status)
        if status == 409:
            raise _refuse(name, ifc.REQUEST_INVALID,
                          f"the host refused the state: {self._word(answer)}",
                          status=status)
        if status == 429:
            raise _refuse(name, ifc.ADAPTER_REFUSED,
                          "the host is rate limited", status=status)
        if status < 0 or status >= 500:
            raise _refuse(name, ifc.ADAPTER_UNKNOWN,
                          f"the host answered {status}", status=status)
        if not 200 <= status < 300:
            raise _refuse(name, ifc.ADAPTER_REFUSED,
                          f"the host answered {status}", status=status)
        for key in answer_keys:
            if key not in answer.body:
                raise _refuse(name, ifc.ADAPTER_REFUSED,
                              f"the answer carries no {key}", status=status)
        return answer.body

    @staticmethod
    def _word(answer):
        word = answer.body.get("error")
        if isinstance(word, str) and 0 < len(word) <= 40 \
                and word.replace("_", "").isalnum():
            return word
        return "refused"

    # -- the calls --------------------------------------------------------
    def status(self, instance=None):
        inst = self._instance(instance)
        return self._call("status", inst)

    def list_sessions(self, instance=None):
        inst = self._instance(instance)
        return self._sessions(self._call("list", inst)["sessions"])

    def _sessions(self, rows):
        if not isinstance(rows, list):
            raise _refuse("list", ifc.ADAPTER_REFUSED,
                          "the listing is not a list")
        out = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("session_id") \
                    or not isinstance(row.get("title"), str):
                raise _refuse("list", ifc.ADAPTER_REFUSED,
                              "a listing row names no session and title")
            metadata = row.get("metadata")
            out.append(HostSession(session_id=row["session_id"],
                                   title=row["title"],
                                   state=row.get("state") or "",
                                   metadata=metadata
                                   if isinstance(metadata, dict) else {}))
        return out

    def read_session(self, sid, instance=None):
        sid = _text(sid, "read", "a session")
        inst = self._instance(instance, sid=sid)
        body = self._call("read", inst, sid=sid)
        if body["session_id"] != sid:
            raise _refuse("read", ifc.ADAPTER_REFUSED,
                          "the answer names another session")
        return HostSession(session_id=sid, title=body["title"],
                           state=body.get("state") or "",
                           metadata=body.get("metadata")
                           if isinstance(body.get("metadata"), dict) else {})

    def create(self, title, metadata, instance=None):
        title = _text(title, "create", "a title")
        if not isinstance(metadata, dict):
            raise _refuse("create", ifc.REQUEST_INVALID,
                          "a create carries its metadata as an object")
        inst = self._instance(instance)
        body = self._call("create", inst, body={"title": title,
                                                "metadata": metadata})
        if not body["session_id"]:
            raise _refuse("create", ifc.ADAPTER_REFUSED, "no session id")
        return HostSession(session_id=body["session_id"],
                           title=body.get("title") or "", metadata=metadata)

    def rename(self, sid, title, instance=None):
        title = _text(title, "rename", "a title")
        inst = self._instance(instance, sid=sid)
        body = self._call("rename", inst, body={"title": title}, sid=sid)
        return HostSession(session_id=sid, title=body["title"])

    def activity(self, sid, instance=None):
        inst = self._instance(instance, sid=sid)
        body = self._call("activity", inst, sid=sid)
        if body["activity"] not in ACTIVITIES:
            raise _refuse("activity", ifc.ADAPTER_REFUSED,
                          "the activity is not one of the three words")
        queued = body["queued"]
        if not isinstance(queued, list) or not all(isinstance(one, str)
                                                   for one in queued):
            raise _refuse("activity", ifc.ADAPTER_REFUSED,
                          "the queued prompts are not a list of ids")
        turn = body["turn"]
        if turn is not None and not isinstance(turn, dict):
            raise _refuse("activity", ifc.ADAPTER_REFUSED,
                          "the turn is neither an object nor none")
        return Activity(activity=body["activity"], turn=turn,
                        queued=tuple(queued))

    def turns(self, sid, instance=None):
        inst = self._instance(instance, sid=sid)
        body = self._call("turns", inst, sid=sid)
        if not isinstance(body["turns"], list):
            raise _refuse("turns", ifc.ADAPTER_REFUSED,
                          "the turns are not a list")
        return body["turns"]

    def prompt(self, sid, text, prompt_id, instance=None, bearer=None,
               resend=True):
        """Send one prompt the governor named, once more if it was swallowed.

        A lost reply is not a lost prompt: the host's own activity and turns
        are read for the prompt id first, and only a prompt the host never saw
        is sent again — with the **same** id, so a copy that did land runs once.
        """
        sid = _text(sid, "prompt", "a session")
        _text(text, "prompt", "a text")
        prompt_id = _text(prompt_id, "prompt", "a prompt id")
        inst = self._instance(instance, sid=sid)
        try:
            self._call("prompt", inst, body={"prompt_id": prompt_id,
                                             "text": text}, sid=sid,
                       bearer=bearer)
        except SessionHostRefused as exc:
            if exc.code != ifc.ADAPTER_UNKNOWN or not resend:
                raise
            seen = self._seen(inst, sid, prompt_id)
            if seen is not None:
                return Prompt(prompt_id, 1, seen, resent=False)
            self._call("prompt", inst, body={"prompt_id": prompt_id,
                                             "text": text}, sid=sid,
                       bearer=bearer)
            return Prompt(prompt_id, 2, "queued", resent=True)
        return Prompt(prompt_id, 1, "queued")

    def steer(self, sid, text, prompt_id, instance=None, bearer=None):
        sid = _text(sid, "steer", "a session")
        _text(text, "steer", "a text")
        prompt_id = _text(prompt_id, "steer", "a prompt id")
        inst = self._instance(instance, sid=sid)
        self._call("steer", inst, body={"prompt_id": prompt_id, "text": text},
                   sid=sid, bearer=bearer)
        return Prompt(prompt_id, 1, "steered")

    def abort(self, sid, prompt_id, instance=None):
        """Abort one **queued** prompt by id (a running turn is not aborted)."""
        sid = _text(sid, "abort", "a session")
        prompt_id = _text(prompt_id, "abort", "a prompt id")
        inst = self._instance(instance, sid=sid)
        return self._call("abort", inst, sid=sid, prompt_id=prompt_id)

    def cancel(self, sid, instance=None):
        """End the running turn; queued prompts are the caller's first (P4)."""
        inst = self._instance(instance, sid=sid)
        body = self._call("cancel", inst, sid=sid)
        return {"session_id": sid, "cancelled": bool(body["cancelled"])}

    def _seen(self, inst, sid, prompt_id):
        try:
            state = self.activity(sid, instance=inst)
        except SessionHostRefused:
            return None
        if prompt_id in state.queued:
            return "queued"
        if state.turn and state.turn.get("prompt_id") == prompt_id:
            return "running"
        try:
            for turn in self.turns(sid, instance=inst):
                if isinstance(turn, dict) and turn.get("prompt_id") == prompt_id:
                    return "ran"
        except SessionHostRefused:
            return None
        return None

    # -- the slot and the row ---------------------------------------------
    def _take(self, lane, slot_key, agent, ttl_seconds, lease_id):
        if self.slots is None:
            raise _refuse("bind", ifc.ARGUMENT_MISSING,
                          "no slot gate: a start takes its slot first")
        try:
            return self.slots.take(lane, slot_key, agent, ttl_seconds, lease_id)
        except ifc.InterfaceRefused as exc:
            raise _refuse("bind", exc.code, exc.detail) from None

    def _write_row(self, *, sid, title, lane, sprint, instance, parent_sid,
                   lease_id, slot_key, read_back, previous_sid=None):
        if self.conn is None:
            raise _refuse("bind", ifc.ARGUMENT_MISSING,
                          "no control store to write the row in")
        stamp = self.now()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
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
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 'active')",
                (sid, title, lane, sprint, instance.instance_id, sid, None,
                 parent_sid, lease_id, stamp, read_back))
            if previous_sid is not None:
                self.conn.execute("UPDATE sessions SET state='missing' "
                                  "WHERE sid=?", (previous_sid,))
            self.conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            self._rollback()
            raise _refuse("bind", ifc.REQUEST_ID_REUSED,
                          f"{sid!r} already has a row, or its parent has none; "
                          f"nothing was written") from None
        except sqlite3.OperationalError as exc:
            self._rollback()
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise _refuse("bind", ifc.LOCK_HELD,
                              "the store is busy; nothing was written") from None
            raise
        except BaseException:
            self._rollback()
            raise

    def _rollback(self):
        try:
            self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _row(self, sid):
        if self.conn is None:
            return None
        row = self.conn.execute("SELECT * FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        return None if row is None else dict(row)

    # -- create-and-bind --------------------------------------------------
    def bind(self, lane, title, lease_id, slot_key, *, parent_sid=None,
             parent_name=None, agent_id=None, instance=None,
             ttl_seconds=None, previous_sid=None):
        """Take the slot, create, read the name back, write the row.

        A lost create reply is reconciled by the lease id (`reconcile`) and the
        binding comes back `unresolved` with its slot still held.
        """
        lane = _text(lane, "bind", "a lane")
        title = _text(title, "bind", "a title")
        lease_id = _text(lease_id, "bind", "a lease id")
        slot_key = _text(slot_key, "bind", "a session key")
        if parent_sid is not None:
            if not isinstance(parent_name, str) or not parent_name.strip():
                raise _refuse("bind", ifc.ARGUMENT_MISSING,
                              "a child names its parent's name")
            if title != child_name(parent_name):
                raise _refuse("bind", ifc.REQUEST_INVALID,
                              f"a child's name is {NAME_PREFIX!r} plus its "
                              f"parent's, and this one is not")
        slot = self._take(lane, slot_key, agent_id,
                          ttl_seconds or self.ttl_seconds, lease_id)
        inst = self._instance(instance)
        metadata = {"lease_id": lease_id, "lane": lane, "session_key": slot_key}
        sprint, lane_part = session_import.split_name(title)
        try:
            created = self.create(title, metadata, instance=inst)
        except SessionHostRefused as exc:
            if exc.code != ifc.ADAPTER_UNKNOWN:
                raise
            return self.reconcile(lease_id, lane=lane, slot_key=slot_key,
                                  slot_id=slot.slot_id, instance=inst,
                                  previous_sid=previous_sid)
        try:
            name = self.read_session(created.session_id, instance=inst).title
            if name != title:
                raise _refuse("bind", ifc.ADAPTER_REFUSED,
                              f"the host calls it {name!r}; no row was written "
                              f"and the handover names it")
            self._write_row(sid=created.session_id, title=title,
                            lane=lane_part or lane, sprint=sprint,
                            instance=inst, parent_sid=parent_sid,
                            lease_id=lease_id, slot_key=slot_key,
                            read_back=name, previous_sid=previous_sid)
        except BaseException:
            self.slots.release(slot.slot_id, slot_key)
            raise
        self._bound = (inst.instance_id, inst.created_at)
        return Binding(ok=True, slot_id=slot.slot_id, slot_key=slot_key,
                       session_id=created.session_id,
                       instance_id=inst.instance_id, title=title,
                       read_back=name)

    def _by_lease(self, inst, lease_id):
        return [one for one in self.list_sessions(instance=inst)
                if one.lease_id == lease_id]

    def reconcile(self, lease_id, *, lane=None, slot_key=None, slot_id=None,
                  instance=None, previous_sid=None, wait=True):
        """Adopt the session whose metadata carries this lease id.

        One look-up, the stated wait, one more look-up: a session that lands
        late is adopted and never created twice. None found is `unresolved`,
        with the slot still held and completion withheld.
        """
        lease_id = _text(lease_id, "reconcile", "a lease id")
        inst = self._instance(instance)
        found = self._by_lease(inst, lease_id)
        waited = False
        if not found and wait:
            (self.wait)(RECONCILE_WAIT_S)
            waited = True
            found = self._by_lease(inst, lease_id)
        if len(found) > 1:
            raise _refuse("reconcile", ifc.REQUEST_ID_REUSED,
                          f"{len(found)} sessions carry the lease id; none is "
                          f"adopted and the handover names them")
        if not found:
            if self.pages is not None:
                self.pages("create_unresolved",
                           {"lease_id": lease_id, "lane": lane})
            return Binding(ok=False, code=ifc.ADAPTER_UNKNOWN,
                           detail="no session carries the lease id after the "
                                  "wait",
                           slot_id=slot_id, slot_key=slot_key,
                           unresolved=True, waited=waited)
        one = found[0]
        row = self._row(one.session_id)
        if row is not None:
            if row.get("lease_id") != lease_id:
                raise _refuse("reconcile", ifc.REQUEST_ID_REUSED,
                              f"{one.session_id!r} has a row with another lease")
            return Binding(ok=True, slot_id=slot_id, slot_key=slot_key,
                           session_id=one.session_id,
                           instance_id=inst.instance_id, title=one.title,
                           read_back=row.get("read_back"), already=True,
                           waited=waited)
        name = self.read_session(one.session_id, instance=inst).title
        lane = lane or (one.metadata or {}).get("lane")
        slot_key = slot_key or (one.metadata or {}).get("session_key")
        sprint, lane_part = session_import.split_name(name)
        parent = None
        if name.startswith(NAME_PREFIX * 2):
            parent = self._parent_of(inst, name)
        self._write_row(sid=one.session_id, title=name, lane=lane_part or lane,
                        sprint=sprint, instance=inst, parent_sid=parent,
                        lease_id=lease_id, slot_key=slot_key, read_back=name,
                        previous_sid=previous_sid)
        self._bound = (inst.instance_id, inst.created_at)
        return Binding(ok=True, slot_id=slot_id, slot_key=slot_key,
                       session_id=one.session_id,
                       instance_id=inst.instance_id, title=name,
                       read_back=name, reconciled=True, waited=waited)

    def _parent_of(self, inst, name):
        """The parent a `">> >> "` child names, when the host still has it."""
        wanted = name[len(NAME_PREFIX):]
        for one in self.list_sessions(instance=inst):
            if one.title == wanted:
                return one.session_id
        return None

    def _scope_of(self, lease_id):
        """The lease's own scope: a re-created session takes it as its key."""
        if self.conn is None:
            return None
        row = self.conn.execute("SELECT scope FROM leases WHERE id=?",
                                (lease_id,)).fetchone()
        return None if row is None else row["scope"]

    def ensure(self, row, lease_id, *, instance=None, slot_key=None,
               parent_name=None):
        """The session a row names is on the host; a deleted idle one is made
        again under the lease the caller names, and the old row reads `missing`."""
        if not isinstance(row, dict) or not row.get("sid"):
            raise _refuse("ensure", ifc.REQUEST_INVALID, "no row to ensure")
        sid = row["sid"]
        inst = self._instance(instance)
        try:
            one = self.read_session(sid, instance=inst)
            return Binding(ok=True, session_id=sid,
                           instance_id=inst.instance_id, title=one.title,
                           read_back=one.title, already=True)
        except SessionHostRefused as exc:
            if exc.code != ifc.KEY_LOOKUP_MISSING:
                raise
        made = self.bind(row.get("lane") or "", row["name"], lease_id,
                         slot_key or self._scope_of(lease_id) or sid,
                         parent_sid=row.get("parent_sid"),
                         parent_name=parent_name, instance=inst,
                         previous_sid=sid)
        return replace(made, recreated=made.ok)

    # -- the bootstrap file -----------------------------------------------
    def bootstrap(self, entries, instance=None):
        """Import the whole list, then reconcile it against the host and the table.

        Every id in the file is read back from the host by `session_import`;
        every session the file, the table and the host disagree about is named
        for the lead — a difference is never skipped.
        """
        if self.conn is None:
            raise _refuse("bootstrap", ifc.ARGUMENT_MISSING,
                          "no control store to import the file into")
        inst = self._instance(instance)

        def reader(host_id):
            one = self.read_session(host_id, instance=inst)
            return {"session_id": one.session_id, "name": one.title}

        file_ids = [one.get("host_session_id") for one in (entries or ())
                    if isinstance(one, dict)]
        imported = session_import.import_bootstrap(self.conn, entries, reader)
        listing = {one.session_id: one
                   for one in self.list_sessions(instance=inst)}
        table = {}
        if self.conn is not None:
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
            if one.lease_id:
                named.append({"session_id": sid, "name": one.title,
                              "where": "the host but neither the file nor "
                                       "the table"})
        return {"imported": imported["imported"],
                "skipped": imported["skipped"],
                "unreadable": imported["unreadable"],
                "named": named,
                "counts": {"file": len([one for one in file_ids if one]),
                           "table": len(table), "host": len(listing)}}

    # -- a wake is a start too --------------------------------------------
    def wake(self, sid, text, prompt_id, *, lane, slot_key, lease_id,
             instance=None, bearer=None):
        """Take the slot, then prompt a retained session.

        A wake starts work, so it takes its slot before the prompt, through the
        same gate a create uses; a refused prompt gives the slot back.
        """
        slot = self._take(lane, slot_key, None, self.ttl_seconds, lease_id)
        try:
            sent = self.prompt(sid, text, prompt_id, instance=instance,
                               bearer=bearer)
        except BaseException:
            self.slots.release(slot.slot_id, slot_key)
            raise
        return sent, slot

    # -- the end of one start ---------------------------------------------
    def release(self, binding):
        """Give the slot back; the row is the governor's to close."""
        if self.slots is None:
            raise _refuse("release", ifc.ARGUMENT_MISSING, "no slot gate")
        if not isinstance(binding, Binding) or not binding.slot_id:
            raise _refuse("release", ifc.ARGUMENT_MISSING, "no slot to release")
        try:
            return self.slots.release(binding.slot_id, binding.slot_key)
        except ifc.InterfaceRefused as exc:
            raise _refuse("release", exc.code, exc.detail) from None
