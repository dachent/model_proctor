#!/usr/bin/env python3
"""state_service — the request/answer transport, the snapshot and the init lock.

Plan 4.3a item 1, settled once so no wave-2 lane invents it:

  * **Requests** are one JSON file per request under `spool/<sid>/`, written
    under a temporary name and renamed, so a crash leaves a `.tmp-` file and
    never a half request. The answer is `ans-<request_id>.json` beside it. There
    is no network listener: nothing here opens a socket, and a session that is
    not the governor never opens `control.db`.
  * **The snapshot** is the one file `status`, `next` and `doctor` read. It
    carries its tick and its tick time. It reads STALE at two tick intervals,
    and a missing, corrupt or wrongly shaped snapshot is stale with its reason:
    a board rendered from no snapshot is reported as unknown, never as healthy.
  * **`init`** runs before a governor exists, so it writes itself — under the
    exclusive lock and only while no governor is running (a fresh snapshot means
    one is). A leftover lock is refused, named with its holder, and never
    broken: breaking a lock on a guess is how two writers appear.

The names this adds to the default are the file names and the two-tick rule;
both are recorded in `docs/steps/S2.md`. Every write is atomic (temp + rename).

Stdlib only, Python 3.10.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402

SNAPSHOT_NAME = "snapshot.json"
LOCK_NAME = "init.lock"
DEFAULT_TICK_SECONDS = 30
STALE_AFTER_TICKS = 2
TEMP_PREFIX = ".tmp-"
_BAD_COMPONENT = ("/", "\\", ":", "..")


class AnswerPending(RuntimeError):
    """The answer file is not there yet; this is not an error and not empty."""

    def __init__(self, sid, request_id):
        self.sid = sid
        self.request_id = request_id
        super().__init__(f"no answer yet for {request_id} in session {sid!r}")


class InitLock(NamedTuple):
    holder: str
    path: str
    at: str


def _now(at=None):
    return str(at) if at is not None else time.strftime("%Y-%m-%dT%H:%M:%S")


def _atomic_write(path, text):
    """Write beside the target and rename; a crash leaves a `.tmp-` file only."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(TEMP_PREFIX + uuid.uuid4().hex + "-" + path.name)
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(str(temporary), str(path))
    return path


def _check_component(value, what, sid=None):
    text = str(value or "")
    if not text or any(part in text for part in _BAD_COMPONENT):
        raise ifc.InterfaceRefused("StateService", "request", ifc.REQUEST_INVALID,
                                   f"{what} is not one path component: {value!r}")
    return text


def session_dir(spool_root, sid):
    sid = _check_component(sid, "sid")
    return Path(spool_root) / sid


def request_path(spool_root, sid, request_id):
    request_id = _check_component(request_id, "request_id", sid=sid)
    return session_dir(spool_root, sid) / f"req-{request_id}.json"


def answer_path(spool_root, sid, request_id):
    request_id = _check_component(request_id, "request_id", sid=sid)
    return session_dir(spool_root, sid) / f"ans-{request_id}.json"


def _request_payload(request):
    return {
        "schema": "bvh.state-request/v1",
        "request_id": request.request_id,
        "sid": request.sid,
        "verb": request.verb,
        "register_revision": request.register_revision,
        "ticket_key": request.ticket_key,
        "payload": request.payload,
        "requested_at": request.requested_at or _now(),
        "resume_hash": request.resume_hash,
    }


def write_request(spool_root, request, at=None):
    """Validate, write under a temp name, rename. Returns the request path."""
    if not isinstance(request, ifc.StateRequest):
        raise ifc.InterfaceRefused("StateService", "submit", ifc.REQUEST_INVALID,
                                   "not a StateRequest")
    _check_component(request.sid, "sid")
    _check_component(request.request_id, "request_id")
    if not str(request.verb or "").strip():
        raise ifc.InterfaceRefused("StateService", "submit", ifc.REQUEST_INVALID,
                                   "no verb")
    if request.register_revision is None or int(request.register_revision) < 0:
        raise ifc.InterfaceRefused("StateService", "submit", ifc.STALE_REVISION,
                                   "a request carries the register revision it "
                                   "loaded")
    body = _request_payload(request)
    body["requested_at"] = at or body["requested_at"]
    path = request_path(spool_root, request.sid, request.request_id)
    return _atomic_write(path, json.dumps(body, indent=2, sort_keys=True) + "\n")


def read_request(path):
    path = Path(path)
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.SPOOL_UNREADABLE,
                                   f"{type(exc).__name__}: {exc}") from None
    except ValueError as exc:
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.SPOOL_UNREADABLE,
                                   f"not JSON: {exc}") from None
    required = ("request_id", "sid", "verb", "register_revision")
    if not isinstance(body, dict) or any(key not in body for key in required):
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.SPOOL_UNREADABLE,
                                   "wrong shape: not a state request")
    return ifc.StateRequest(
        request_id=body["request_id"], sid=body["sid"], verb=body["verb"],
        register_revision=int(body["register_revision"]),
        ticket_key=body.get("ticket_key"), payload=body.get("payload") or {},
        requested_at=body.get("requested_at") or "",
        resume_hash=body.get("resume_hash"))


def write_answer(spool_root, answer):
    if not isinstance(answer, ifc.StateAnswer):
        raise ifc.InterfaceRefused("StateService", "write_answer",
                                   ifc.REQUEST_INVALID, "not a StateAnswer")
    if not answer.answered_at and answer.ok:
        raise ifc.InterfaceRefused("StateService", "write_answer",
                                   ifc.REQUEST_INVALID,
                                   "an answer records when it was written")
    sid = _session_of_answer(spool_root, answer)
    body = {
        "schema": "bvh.state-answer/v1",
        "request_id": answer.request_id,
        "ok": bool(answer.ok),
        "code": answer.code,
        "payload": answer.payload,
        "answered_at": answer.answered_at or _now(),
        "register_revision": answer.register_revision,
    }
    return _atomic_write(answer_path(spool_root, sid, answer.request_id),
                         json.dumps(body, indent=2, sort_keys=True) + "\n")


def _session_of_answer(spool_root, answer):
    """The session a request belongs to, read from its request file."""
    spool_root = Path(spool_root)
    request_id = _check_component(answer.request_id, "request_id")
    if answer.payload and answer.payload.get("sid"):
        return _check_component(answer.payload["sid"], "sid")
    for directory in spool_root.iterdir() if spool_root.is_dir() else []:
        candidate = directory / f"req-{request_id}.json"
        if candidate.is_file():
            return directory.name
    raise ifc.InterfaceRefused("StateService", "write_answer", ifc.ARGUMENT_MISSING,
                               f"no request {request_id} to answer in "
                               f"{spool_root}; the session is unknown")


def read_answer(spool_root, sid, request_id):
    path = answer_path(spool_root, sid, request_id)
    if not path.is_file():
        raise AnswerPending(sid, request_id)
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ifc.InterfaceRefused("StateService", "read_answer",
                                   ifc.SPOOL_UNREADABLE,
                                   f"{type(exc).__name__}: {exc}") from None
    if (not isinstance(body, dict) or "ok" not in body
            or "request_id" not in body):
        raise ifc.InterfaceRefused("StateService", "read_answer",
                                   ifc.SPOOL_UNREADABLE,
                                   "wrong shape: not a state answer")
    return ifc.StateAnswer(
        request_id=body["request_id"], ok=bool(body["ok"]),
        code=body.get("code"), payload=body.get("payload") or {},
        answered_at=body.get("answered_at") or "",
        register_revision=body.get("register_revision"))


def await_answer(spool_root, sid, request_id, timeout=300.0, poll=0.25,
                 sleeper=time.sleep):
    """Poll for the answer file; an unanswered request is pending, never empty."""
    deadline = time.monotonic() + float(timeout)
    while True:
        try:
            return read_answer(spool_root, sid, request_id)
        except AnswerPending:
            if time.monotonic() >= deadline:
                raise AnswerPending(sid, request_id) from None
            sleeper(poll)


def snapshot_path(state_root):
    return Path(state_root) / SNAPSHOT_NAME


def _parse_time(text):
    for shape in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return time.mktime(time.strptime(text, shape))
        except (TypeError, ValueError):
            continue
    return None


def write_snapshot(state_root, payload, tick, at=None):
    """The governor writes it at the end of a tick, atomically."""
    body = {
        "schema": "bvh.snapshot/v1",
        "tick": int(tick),
        "tick_at": _now(at),
        "payload": payload,
    }
    return _atomic_write(snapshot_path(state_root),
                         json.dumps(body, indent=2, sort_keys=True) + "\n")


def read_snapshot(state_root, now=None, tick_seconds=DEFAULT_TICK_SECONDS):
    """The snapshot, or one that is stale with the reason it is stale.

    A missing or unreadable snapshot is never fresh: the caller gets
    `stale=True` and a reason, so `status` reports unknown rather than healthy.
    """
    path = snapshot_path(state_root)
    if not path.is_file():
        return ifc.Snapshot(tick=0, tick_at="", payload={}, stale=True,
                            reason="snapshot_missing")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ifc.Snapshot(tick=0, tick_at="", payload={}, stale=True,
                            reason="snapshot_unreadable")
    if (not isinstance(body, dict) or "tick" not in body
            or "tick_at" not in body or "payload" not in body):
        return ifc.Snapshot(tick=0, tick_at="", payload={}, stale=True,
                            reason="snapshot_unreadable")
    written = _parse_time(body["tick_at"])
    reference = _parse_time(now) if now is not None else time.time()
    if written is None or reference is None:
        return ifc.Snapshot(tick=int(body["tick"]), tick_at=str(body["tick_at"]),
                            payload=body["payload"] or {}, stale=True,
                            reason="snapshot_unreadable")
    age = reference - written
    stale = age >= STALE_AFTER_TICKS * float(tick_seconds)
    return ifc.Snapshot(tick=int(body["tick"]), tick_at=str(body["tick_at"]),
                        payload=body["payload"] or {}, stale=stale,
                        reason="snapshot_stale" if stale else None)


def lock_path(state_root):
    return Path(state_root) / LOCK_NAME


class init_lock:
    """The exclusive lock `init` writes under (4.3a item 1).

    Refused while the lock exists (with the holder named and the manual step
    stated) and while a governor is running (a snapshot younger than two
    ticks). A leftover lock is never broken here.
    """

    def __init__(self, state_root, holder, now=None,
                 tick_seconds=DEFAULT_TICK_SECONDS):
        self.state_root = Path(state_root)
        self.holder = str(holder)
        self.now = now
        self.tick_seconds = tick_seconds
        self.lock = None
        self._taken = False

    def __enter__(self):
        self.state_root.mkdir(parents=True, exist_ok=True)
        snapshot = read_snapshot(self.state_root, now=self.now,
                                 tick_seconds=self.tick_seconds)
        if not snapshot.stale:
            raise ifc.InterfaceRefused(
                "StateService", "init", ifc.LOCK_HELD,
                f"a governor is running (snapshot tick {snapshot.tick} at "
                f"{snapshot.tick_at}); init writes only while none runs")
        path = lock_path(self.state_root)
        body = json.dumps({"holder": self.holder, "at": _now(self.now)},
                          sort_keys=True)
        try:
            descriptor = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            held = self._holder_of(path)
            raise ifc.InterfaceRefused(
                "StateService", "init", ifc.LOCK_HELD,
                f"the init lock is held by {held!r}; remove {path} by hand once "
                "you know that init is not running") from None
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(body)
        except OSError as exc:
            path.unlink(missing_ok=True)
            raise ifc.InterfaceRefused("StateService", "init", ifc.SPOOL_UNREADABLE,
                                       f"{type(exc).__name__}: {exc}") from None
        self._taken = True
        self.lock = InitLock(holder=self.holder, path=str(path),
                             at=_now(self.now))
        return self.lock

    def __exit__(self, exc_type, exc, tb):
        if self._taken:
            try:
                lock_path(self.state_root).unlink()
            except FileNotFoundError:
                pass
        self._taken = False
        return False

    @staticmethod
    def _holder_of(path):
        try:
            return json.loads(path.read_text(encoding="utf-8")).get("holder") or "unknown"
        except FileNotFoundError:
            return "unknown"
        except (OSError, ValueError):
            raise ifc.InterfaceRefused("StateService", "init", ifc.SPOOL_UNREADABLE,
                                       f"the lock file {path} is unreadable; its "
                                       "holder is unknown") from None
