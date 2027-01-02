#!/usr/bin/env python3
"""state_service — the request/answer transport, the snapshot and the init lock.

Plan 4.3a item 1, settled once so no wave-2 lane invents it:

  * **Requests** are one JSON file per request under `spool/<sid>/`, written
    under a temporary name and renamed, so a crash leaves a `.tmp-` file and
    never a half request. The answer is `ans-<request_id>.json` beside it. There
    is no network listener: nothing here opens a socket, and a session that is
    not the governor never opens `control.db`.
  * **Identifiers** are one strict shape on the way in and on the way out:
    `[A-Za-z0-9._-]{1,64}`, no trailing dot, not `.` or `..`, not a Windows
    device name, and no case-only collision with an entry already there. A body
    whose `sid` or `request_id` is not the one its path names refuses, and a
    request id that is already present is refused rather than overwritten.
  * **The snapshot** is the one file `status`, `next` and `doctor` read. It
    carries its tick and its tick time and a payload; it reads STALE at two tick
    intervals; a snapshot that is missing, zero-byte, corrupt, of the wrong
    shape, dated in the future or without a payload is STALE with the reason,
    and is never read as a healthy board.
  * **`init`** runs before a governor exists, so it writes itself — under the
    exclusive lock and only while no governor is running. A corrupt snapshot
    means whether one runs is unknown, so init refuses; a lock of any wrong
    shape refuses and names the file to remove by hand. A lock is never broken
    on a guess: breaking one is how two writers appear.

The names this adds to the default are the file names and the two-tick rule;
both are recorded in `docs/steps/S2.md`. Every write is atomic (temp + rename).

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import interfaces as ifc  # noqa: E402

REQUEST_SCHEMA = "bvh.state-request/v1"
ANSWER_SCHEMA = "bvh.state-answer/v1"
SNAPSHOT_SCHEMA = "bvh.snapshot/v1"
# The wire keys a consumer reads; the freeze hashes them (E2).
REQUEST_KEYS = ("schema", "request_id", "sid", "verb", "register_revision",
                "ticket_key", "payload", "requested_at", "resume_hash")
ANSWER_KEYS = ("schema", "request_id", "ok", "code", "payload", "answered_at",
               "register_revision")
SNAPSHOT_KEYS = ("schema", "tick", "tick_at", "payload")
SNAPSHOT_NAME = "snapshot.json"
LOCK_NAME = "init.lock"
DEFAULT_TICK_SECONDS = 30
STALE_AFTER_TICKS = 2
TEMP_PREFIX = ".tmp-"

# One shape for every identifier either side of the spool.
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DEVICE_NAMES = ({"CON", "PRN", "AUX", "NUL"}
                 | {"COM%d" % n for n in range(1, 10)}
                 | {"LPT%d" % n for n in range(1, 10)})
_MANUAL_LOCK_STEP = (
    "check that no init is running, then remove {path} by hand; a lock is "
    "never broken on a guess")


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


# A file that `os.replace` is putting in place can refuse an open for a few
# milliseconds on Windows: a reader (or a second writer) that arrives in that
# window must wait, not fail. Only these errors are retried; anything else is
# answered at once, and nothing is ever read as empty or written as a success.
SHARING_WINERRORS = (5, 32, 33)      # access denied, sharing, lock violation
READ_RETRY_SECONDS = 0.5
BUSY_PREFIX = "the spool file is being replaced (locked)"


class SpoolBusy(RuntimeError):
    """A sharing error that outlasted the short retry window."""

    def __init__(self, path, error):
        self.path = str(path)
        self.error = error
        super().__init__(f"{self.path}: {type(error).__name__}: {error}")


def _sharing(error):
    """True for the transient "a replace holds this file" errors, nothing else."""
    if not isinstance(error, OSError):
        return False
    if getattr(error, "winerror", None) in SHARING_WINERRORS:
        return True
    return error.errno == 13 or isinstance(error, PermissionError)


def _retrying(action, path, seconds=READ_RETRY_SECONDS, sleeper=time.sleep):
    """Run one file action; retry a sharing error for at most `seconds`."""
    deadline = time.monotonic() + float(seconds)
    delay = 0.005
    while True:
        try:
            return action()
        except OSError as error:
            if not _sharing(error):
                raise
            if time.monotonic() >= deadline:
                raise SpoolBusy(path, error) from None
            sleeper(delay)
            delay = min(delay * 2, 0.05)


def _busy_refusal(call, busy):
    return ifc.InterfaceRefused(
        "StateService", call, ifc.SPOOL_UNREADABLE,
        f"{BUSY_PREFIX}: {busy.path}: {type(busy.error).__name__}: "
        f"{busy.error}")


def _atomic_write(path, text, call):
    """Write beside the target and rename; a crash leaves a `.tmp-` file only."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(TEMP_PREFIX + uuid.uuid4().hex + "-" + path.name)
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        _retrying(lambda: os.replace(str(temporary), str(path)), path)
    except Exception as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        if isinstance(exc, SpoolBusy):
            raise _busy_refusal(call, exc) from None
        raise ifc.InterfaceRefused(
            "StateService", call, ifc.SPOOL_UNREADABLE,
            f"{type(exc).__name__}: {exc}") from None
    return path


def _check_id(value, what, code=ifc.REQUEST_INVALID, sid=None):
    """One identifier: the strict shape, no device name, no case collision."""
    text = value if isinstance(value, str) else ""
    if ID_PATTERN.fullmatch(text) is None:
        raise ifc.InterfaceRefused("StateService", what, code,
                                   f"{value!r} is not an identifier "
                                   f"({ID_PATTERN.pattern})")
    if text.endswith("."):
        raise ifc.InterfaceRefused("StateService", what, code,
                                   f"{value!r} ends with a dot")
    if text.split(".")[0].upper() in _DEVICE_NAMES:
        raise ifc.InterfaceRefused("StateService", what, code,
                                   f"{value!r} is a Windows device name")
    return text


def _no_case_collision(directory, name):
    """A name that differs only in case from an existing entry refuses."""
    directory = Path(directory)
    if not directory.is_dir():
        return
    wanted = name.casefold()
    for entry in directory.iterdir():
        if entry.name.casefold() == wanted and entry.name != name:
            raise ifc.InterfaceRefused(
                "StateService", "request", ifc.CASE_COLLISION,
                f"{name!r} differs only in case from {entry.name!r}")


def session_dir(spool_root, sid):
    sid = _check_id(sid, "request")
    root = Path(spool_root)
    _no_case_collision(root, sid)
    return root / sid


def request_path(spool_root, sid, request_id):
    request_id = _check_id(request_id, "request", sid=sid)
    directory = session_dir(spool_root, sid)
    _no_case_collision(directory, f"req-{request_id}.json")
    return directory / f"req-{request_id}.json"


def answer_path(spool_root, sid, request_id):
    request_id = _check_id(request_id, "request", sid=sid)
    directory = session_dir(spool_root, sid)
    _no_case_collision(directory, f"ans-{request_id}.json")
    return directory / f"ans-{request_id}.json"


def _request_payload(request, at=None):
    return {
        "schema": REQUEST_SCHEMA,
        "request_id": request.request_id,
        "sid": request.sid,
        "verb": request.verb,
        "register_revision": request.register_revision,
        "ticket_key": request.ticket_key,
        "payload": request.payload,
        "requested_at": at or request.requested_at or _now(),
        "resume_hash": request.resume_hash,
    }


request_body = _request_payload


def write_request(spool_root, request, at=None):
    """Validate, write under a temp name, rename. Returns the request path."""
    if not isinstance(request, ifc.StateRequest):
        raise ifc.InterfaceRefused("StateService", "submit", ifc.REQUEST_INVALID,
                                   "not a StateRequest")
    _check_id(request.sid, "request")
    _check_id(request.request_id, "request")
    if not str(request.verb or "").strip():
        raise ifc.InterfaceRefused("StateService", "submit", ifc.REQUEST_INVALID,
                                   "no verb")
    if (request.register_revision is None
            or isinstance(request.register_revision, bool)
            or not isinstance(request.register_revision, int)
            or request.register_revision < 0):
        raise ifc.InterfaceRefused("StateService", "submit", ifc.STALE_REVISION,
                                   "a request carries the register revision it "
                                   "loaded, as a whole number")
    path = request_path(spool_root, request.sid, request.request_id)
    if path.exists():
        raise ifc.InterfaceRefused("StateService", "submit",
                                   ifc.REQUEST_ID_REUSED,
                                   f"{path} already holds a request; an id is "
                                   "used once")
    body = _request_payload(request, at=at)
    return _atomic_write(path, json.dumps(body, indent=2, sort_keys=True) + "\n",
                         call="write_request")


def read_request(path):
    """Read one request file; its body must be the one its path names."""
    path = Path(path)
    try:
        raw = _retrying(lambda: path.read_text(encoding="utf-8"), path)
    except SpoolBusy as busy:
        raise _busy_refusal("read_request", busy) from None
    except (OSError, ValueError) as exc:  # ValueError: the file is not UTF-8
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.SPOOL_UNREADABLE,
                                   f"{type(exc).__name__}: {exc}") from None
    return parse_request(raw, path)


def parse_request(raw, path=None):
    """The request a body states; `path` names it when a file gave the body.

    The bytes are read once by the caller: this parses them and hashes nothing
    else (B2). `path` is used only for the file's own id and folder.
    """
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.SPOOL_UNREADABLE,
                                   f"not JSON: {exc}") from None
    required = ("request_id", "sid", "verb", "register_revision")
    if not isinstance(body, dict) or any(key not in body for key in required):
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.SPOOL_UNREADABLE,
                                   "wrong shape: not a state request")
    match = re.match(r"^req-(.+)\.json$", path.name) if path is not None else None
    named_id = match.group(1) if match else None
    folder = path.parent.name if path is not None else None
    for value, what in ((body["request_id"], "request_id"), (body["sid"], "sid")):
        if not isinstance(value, str):
            raise ifc.InterfaceRefused("StateService", "read_request",
                                       ifc.SPOOL_UNREADABLE,
                                       f"{what} is not a string")
        _check_id(value, "read_request", code=ifc.SPOOL_UNREADABLE)
    if named_id is not None and body["request_id"] != named_id:
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.REQUEST_NOT_BOUND,
                                   f"the body names {body['request_id']!r} but "
                                   f"the file is {named_id!r}")
    if folder is not None and body["sid"] != folder:
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.REQUEST_NOT_BOUND,
                                   f"the body names sid {body['sid']!r} but the "
                                   f"folder is {folder!r}")
    revision = body["register_revision"]
    if (isinstance(revision, bool) or not isinstance(revision, int)
            or revision < 0):
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.REQUEST_INVALID,
                                   f"register_revision {revision!r} is not a "
                                   "whole number")
    if not str(body["verb"] or "").strip():
        raise ifc.InterfaceRefused("StateService", "read_request",
                                   ifc.REQUEST_INVALID, "no verb")
    return ifc.StateRequest(
        request_id=body["request_id"], sid=body["sid"], verb=body["verb"],
        register_revision=revision, ticket_key=body.get("ticket_key"),
        payload=body.get("payload") or {},
        requested_at=body.get("requested_at") or "",
        resume_hash=body.get("resume_hash"))


def _session_of_answer(spool_root, answer):
    """The session the request belongs to, read from the request file."""
    spool_root = Path(spool_root)
    request_id = _check_id(answer.request_id, "write_answer")
    if answer.payload and answer.payload.get("sid"):
        asked_in = _check_id(answer.payload["sid"], "write_answer")
        if not request_path(spool_root, asked_in, request_id).is_file():
            raise ifc.InterfaceRefused(
                "StateService", "write_answer", ifc.ANSWER_NOT_BOUND,
                f"no request {request_id} in session {asked_in!r}")
        return asked_in
    asked = sorted(directory.name
                   for directory in (spool_root.iterdir()
                                     if spool_root.is_dir() else [])
                   if (directory / f"req-{request_id}.json").is_file())
    if not asked:
        raise ifc.InterfaceRefused("StateService", "write_answer",
                                   ifc.ARGUMENT_MISSING,
                                   f"no request {request_id} to answer in "
                                   f"{spool_root}; the session is unknown")
    if len(asked) > 1:
        raise ifc.InterfaceRefused(
            "StateService", "write_answer", ifc.ANSWER_NOT_BOUND,
            f"request {request_id} is open in {asked}; an answer names the "
            "session it is for in its payload, because one request id may be "
            "used once per session")
    return asked[0]


def answer_body(answer, at=None):
    """The answer file's body; the freeze hashes its keys (E2)."""
    return {
        "schema": ANSWER_SCHEMA,
        "request_id": answer.request_id,
        "ok": answer.ok,
        "code": answer.code,
        "payload": answer.payload,
        "answered_at": at or answer.answered_at or _now(),
        "register_revision": answer.register_revision,
    }


def write_answer(spool_root, answer):
    if not isinstance(answer, ifc.StateAnswer):
        raise ifc.InterfaceRefused("StateService", "write_answer",
                                   ifc.REQUEST_INVALID, "not a StateAnswer")
    if not isinstance(answer.ok, bool):
        raise ifc.InterfaceRefused("StateService", "write_answer",
                                   ifc.REQUEST_INVALID,
                                   "ok is a JSON boolean, not a word or a number")
    if answer.ok and not answer.answered_at:
        raise ifc.InterfaceRefused("StateService", "write_answer",
                                   ifc.REQUEST_INVALID,
                                   "an answer records when it was written")
    if not answer.ok and not answer.code:
        raise ifc.InterfaceRefused("StateService", "write_answer",
                                   ifc.REQUEST_INVALID,
                                   "a refused answer carries its code")
    sid = _session_of_answer(spool_root, answer)
    target = answer_path(spool_root, sid, answer.request_id)
    if target.exists():
        raise ifc.InterfaceRefused(
            "StateService", "write_answer", ifc.REQUEST_ID_REUSED,
            f"{target} already holds the answer to {answer.request_id}; an "
            "answer is written once")
    body = answer_body(answer)
    return _atomic_write(target,
                         json.dumps(body, indent=2, sort_keys=True) + "\n",
                         call="write_answer")


def read_answer(spool_root, sid, request_id):
    path = answer_path(spool_root, sid, request_id)
    if not path.is_file():
        raise AnswerPending(sid, request_id)
    try:
        raw = _retrying(lambda: path.read_text(encoding="utf-8"), path)
    except SpoolBusy as busy:
        raise _busy_refusal("read_answer", busy) from None
    except (OSError, ValueError) as exc:
        raise ifc.InterfaceRefused("StateService", "read_answer",
                                   ifc.SPOOL_UNREADABLE,
                                   f"{type(exc).__name__}: {exc}") from None
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ifc.InterfaceRefused("StateService", "read_answer",
                                   ifc.SPOOL_UNREADABLE,
                                   f"not JSON: {exc}") from None
    if (not isinstance(body, dict) or not isinstance(body.get("ok"), bool)
            or "request_id" not in body):
        raise ifc.InterfaceRefused("StateService", "read_answer",
                                   ifc.SPOOL_UNREADABLE,
                                   "wrong shape: not a state answer (ok is a "
                                   "JSON boolean)")
    if body["request_id"] != request_id:
        raise ifc.InterfaceRefused("StateService", "read_answer",
                                   ifc.ANSWER_NOT_BOUND,
                                   f"the answer names {body['request_id']!r}, "
                                   f"not {request_id!r}")
    return ifc.StateAnswer(
        request_id=body["request_id"], ok=body["ok"], code=body.get("code"),
        payload=body.get("payload") or {},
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
        except ifc.InterfaceRefused as exc:
            if not (exc.code == ifc.SPOOL_UNREADABLE
                    and BUSY_PREFIX in (exc.detail or "")):
                raise
            if time.monotonic() >= deadline:
                raise                       # the refusal, with the error in it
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


def snapshot_body(payload, tick, at=None):
    """The snapshot file's body; the freeze hashes its keys (E2)."""
    return {
        "schema": SNAPSHOT_SCHEMA,
        "tick": int(tick),
        "tick_at": _now(at),
        "payload": payload,
    }


def write_snapshot(state_root, payload, tick, at=None):
    """The governor writes it at the end of a tick, atomically."""
    if payload is None:
        raise ifc.InterfaceRefused("StateService", "write_snapshot",
                                   ifc.REQUEST_INVALID,
                                   "a snapshot carries a payload, even an empty one")
    body = snapshot_body(payload, tick, at=at)
    return _atomic_write(snapshot_path(state_root),
                         json.dumps(body, indent=2, sort_keys=True) + "\n",
                         call="write_snapshot")


def _stale(tick, tick_at, payload, reason):
    return ifc.Snapshot(tick=tick, tick_at=tick_at, payload=payload,
                        stale=True, reason=reason)


def read_snapshot(state_root, now=None, tick_seconds=DEFAULT_TICK_SECONDS):
    """The snapshot, or one that is stale with the reason it is stale.

    A missing, zero-byte, corrupt, wrongly shaped, payload-less or future-dated
    snapshot is never fresh: the caller gets `stale=True` and a reason, so
    `status` reports unknown rather than healthy.
    """
    path = snapshot_path(state_root)
    if not path.is_file():
        return _stale(0, "", {}, "snapshot_missing")
    try:
        if path.stat().st_size == 0:
            return _stale(0, "", {}, "snapshot_unreadable")
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _stale(0, "", {}, "snapshot_unreadable")
    if (not isinstance(body, dict) or "tick" not in body
            or "tick_at" not in body or "payload" not in body
            or not isinstance(body["tick"], int)
            or isinstance(body["tick"], bool)
            or body["tick"] < 0):
        return _stale(0, "", {}, "snapshot_unreadable")
    if not isinstance(body["payload"], dict):
        return _stale(int(body["tick"]), str(body["tick_at"]), {},
                      "snapshot_no_payload")
    written = _parse_time(body["tick_at"])
    reference = _parse_time(now) if now is not None else time.time()
    if written is None or reference is None:
        return _stale(int(body["tick"]), str(body["tick_at"]),
                      body["payload"], "snapshot_unreadable")
    age = reference - written
    if age < 0:
        return ifc.Snapshot(tick=int(body["tick"]), tick_at=str(body["tick_at"]),
                            payload=body["payload"], stale=True,
                            reason="snapshot_future")
    stale = age >= STALE_AFTER_TICKS * float(tick_seconds)
    return ifc.Snapshot(tick=int(body["tick"]), tick_at=str(body["tick_at"]),
                        payload=body["payload"], stale=stale,
                        reason="snapshot_stale" if stale else None)


def lock_path(state_root):
    return Path(state_root) / LOCK_NAME


#: The release record: the one file that names the release in force, its
#: configuration and its store (LED-1 R24). Replacing it is the switch.
AUTHORIZED_NAME = "authorized.json"


def canonical_root(state_root):
    """One spelling for a state root: extended prefix off, resolved, case-folded.

    Windows hands the same folder several spellings (`\\\\?\\C:\\...`, an 8.3
    name, either case, a trailing separator). The lock is keyed on this, and so
    is every comparison a switch makes, so two spellings are one root (Y-7).
    """
    text = os.fspath(state_root)
    if os.name == "nt":
        if text.startswith("\\\\?\\UNC\\"):
            text = "\\\\" + text[len("\\\\?\\UNC\\"):]
        elif text.startswith("\\\\?\\"):
            text = text[len("\\\\?\\"):]
    return os.path.normcase(os.path.realpath(os.path.abspath(text)))


def root_key(state_root):
    """The state root's one key: 24 hex digits of the canonical spelling."""
    return hashlib.sha256(
        canonical_root(state_root).encode("utf-8", "surrogatepass")
    ).hexdigest()[:24]


def same_root(one, other):
    """Two spellings of one state root (extended prefix, case, 8.3 names)."""
    return canonical_root(one) == canonical_root(other)


def _configuration(config):
    """A configuration as an object: the mapping itself or the file it names."""
    if isinstance(config, dict):
        return config
    path = Path(os.fspath(config))
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ifc.InterfaceRefused(
            "StateService", "authorized", ifc.SCHEMA_REFUSED,
            "%s cannot be read (%s)" % (path, type(exc).__name__)) from None
    if not isinstance(body, dict):
        raise ifc.InterfaceRefused(
            "StateService", "authorized", ifc.SCHEMA_REFUSED,
            "%s is not a configuration" % (path,))
    return body


def authorized_path(state_root=None, config=None):
    """The release record's path: the configuration's `authorized`, or the root's.

    A configuration names the record every start reads; without one, the record
    stands beside the store, where every command that is given only a state root
    finds it.
    """
    named = None
    if config is not None:
        named = _configuration(config).get("authorized")
    if isinstance(named, str) and named.strip():
        return Path(named)
    if state_root is None:
        raise ifc.InterfaceRefused(
            "StateService", "authorized", ifc.ARGUMENT_MISSING,
            "no state root and no configuration: the release record is unknown")
    return Path(state_root) / AUTHORIZED_NAME


def authorized_record(state_root=None, config=None):
    """The release in force: {revision, config, store}, or None when none is.

    A record that is there and cannot be read refuses by name: it is the one
    thing that names the store, and a broken one is not "no record" (Y-6).
    """
    path = authorized_path(state_root, config)
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ifc.InterfaceRefused(
            "StateService", "authorized", ifc.SCHEMA_REFUSED,
            "the release record %s cannot be read (%s)"
            % (path, type(exc).__name__)) from None
    if not isinstance(body, dict) or not isinstance(body.get("revision"), str) \
            or not body["revision"].strip():
        raise ifc.InterfaceRefused(
            "StateService", "authorized", ifc.SCHEMA_REFUSED,
            "%s names no revision" % (path,))
    for key in ("config", "store"):
        value = body.get(key)
        if value is not None and (not isinstance(value, str)
                                  or not os.path.isabs(value)):
            raise ifc.InterfaceRefused(
                "StateService", "authorized", ifc.SCHEMA_REFUSED,
                "%s names no absolute %r (%r)" % (path, key, value))
    return body


def store_path(state_root=None, config=None):
    """The one answer to "which store is in force": the record's, else the config's.

    The governor, `ops.py`, `pin_g0.py`, the backup and restore verbs, the views
    and the scheduled task's own tick all ask this function. The record's
    `store` wins over the configuration's `db` because a schema change moves the
    store beside the old one and the record is the one thing that says which.
    """
    body = authorized_record(state_root, config)
    if body is not None and body.get("store"):
        return Path(body["store"])
    if config is not None:
        db = _configuration(config).get("db")
        if isinstance(db, str) and db.strip():
            return Path(db)
    if state_root is None:
        raise ifc.InterfaceRefused(
            "StateService", "authorized", ifc.ARGUMENT_MISSING,
            "no state root and no configuration: the store is unknown")
    return Path(state_root) / "control.db"


def write_authorized(target, body):
    """Write the release record under a temporary name and one replace.

    This call is the switch: before it the record names the old release, its
    configuration and its store; after it, the new three. There is no state
    between the two.
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    try:
        temporary.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")
        os.replace(str(temporary), str(target))
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise ifc.InterfaceRefused(
            "StateService", "authorized", ifc.SPOOL_UNREADABLE,
            "%s cannot be written (%s)"
            % (target, type(exc).__name__)) from None
    return target


#: The one named mutex for a state root: the governor's, the installer's and an
#: init's. It lives in core so every writer takes the same one (LED-1 R24 step 1:
#: one install lock, the governor's own, no new kind).
LOCK_PREFIX = "Global\\bvh-governor-"
ERROR_ALREADY_EXISTS = 183


class GovernorLock:
    """One named mutex for the life of the process, per resolved state root.

    `Global\\` so a scheduled task in another logon session is excluded too; the
    name carries a digest of the **resolved** root, so two projects on one machine
    never refuse each other. A mutex that cannot be opened counts as held: an
    unreadable exclusion is not an exclusion.

    The governor takes it at start and keeps it for the process; `init_lock` and
    the installer take the same one, so a governor cannot start while an init, a
    restore or an install runs, and none of those can begin while a governor
    holds it.
    """

    def __init__(self, state_root, kernel=None):
        self.root = canonical_root(state_root)
        self.name = LOCK_PREFIX + root_key(state_root)
        self._kernel = kernel
        self._handle = None

    @property
    def held(self):
        return self._handle is not None

    def acquire(self):
        if os.name != "nt":
            raise ifc.InterfaceRefused(
                "StateService", "lock", ifc.LOCK_HELD,
                "the single-instance lock is a Windows mutex; on a platform "
                "without it the exclusion reads as held")
        if self._handle is not None:
            return True
        import ctypes
        kernel = self._kernel or ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel = kernel
        try:
            handle = kernel.CreateMutexW(None, False, self.name)
        except OSError:
            return False
        if not handle:
            return False
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self):
        if self._handle is None:
            return False
        self._kernel.CloseHandle(self._handle)
        self._handle = None
        return True


def _read_lock(path):
    """The holder record, or a refusal naming the file to remove by hand."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise ifc.InterfaceRefused(
            "StateService", "init", ifc.SPOOL_UNREADABLE,
            f"the lock file {path} cannot be read ({type(exc).__name__}); "
            + _MANUAL_LOCK_STEP.format(path=path)) from None
    try:
        body = json.loads(raw)
    except ValueError:
        raise ifc.InterfaceRefused(
            "StateService", "init", ifc.SPOOL_UNREADABLE,
            f"the lock file {path} is not JSON; "
            + _MANUAL_LOCK_STEP.format(path=path)) from None
    if not isinstance(body, dict) or not isinstance(body.get("holder"), str):
        raise ifc.InterfaceRefused(
            "StateService", "init", ifc.SPOOL_UNREADABLE,
            f"the lock file {path} is not a holder record; "
            + _MANUAL_LOCK_STEP.format(path=path))
    return body


class init_lock:
    """The exclusive lock `init` writes under (4.3a item 1).

    Three exclusions, in this order, and each is taken before the snapshot is
    read — a fresh state root (no snapshot yet) and an old one alike:

      1. **the governor's own mutex** (`GovernorLock`): a running governor, an
         install, a restore or a second init is `lock_held`; `now` moves only
         the snapshot's staleness, never the mutex;
      2. **a snapshot younger than two ticks** is a governor running
         (`lock_held`);
      3. **a snapshot that cannot be read** means whether one runs is unknown,
         so init does not proceed (`snapshot_unreadable`).

    The lock file is then created exclusive; a file already there is
    `lock_held`, with its holder named and the manual step stated. An **empty**
    lock file is a half-written init, not a corrupt record: it is held, and the
    manual step is the way out.
    """

    def __init__(self, state_root, holder, now=None,
                 tick_seconds=DEFAULT_TICK_SECONDS):
        self.state_root = Path(state_root)
        self.holder = str(holder)
        self.now = now
        self.tick_seconds = tick_seconds
        self.lock = None
        self._taken = False
        self._governor = None

    def __enter__(self):
        self.state_root.mkdir(parents=True, exist_ok=True)
        self._governor = GovernorLock(self.state_root)
        if not self._governor.acquire():
            raise ifc.InterfaceRefused(
                "StateService", "init", ifc.LOCK_HELD,
                f"a governor holds {self._governor.name} on this state root; "
                "init, a restore and an install write only while none runs")
        try:
            snapshot = read_snapshot(self.state_root, now=self.now,
                                     tick_seconds=self.tick_seconds)
            if snapshot.reason in ("snapshot_unreadable", "snapshot_no_payload",
                                   "snapshot_future"):
                raise ifc.InterfaceRefused(
                    "StateService", "init", ifc.SNAPSHOT_UNREADABLE,
                    f"{snapshot_path(self.state_root)} cannot be read "
                    f"({snapshot.reason}); whether a governor runs is unknown. "
                    "Repair or remove it by hand once you have checked, then run "
                    "init again")
            if not snapshot.stale:
                raise ifc.InterfaceRefused(
                    "StateService", "init", ifc.LOCK_HELD,
                    f"a governor is running (snapshot tick {snapshot.tick} at "
                    f"{snapshot.tick_at}); init writes only while none runs")
            path = lock_path(self.state_root)
            body = json.dumps({"holder": self.holder, "at": _now(self.now)},
                              sort_keys=True)
            try:
                descriptor = os.open(str(path),
                                     os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                empty = False
                try:
                    empty = Path(path).stat().st_size == 0
                except OSError:
                    pass
                if empty:
                    raise ifc.InterfaceRefused(
                        "StateService", "init", ifc.LOCK_HELD,
                        f"the init lock {path} is empty: a half-written init "
                        "left it; it is held, not a broken record. "
                        + _MANUAL_LOCK_STEP.format(path=path)) from None
                held = _read_lock(path).get("holder")
                raise ifc.InterfaceRefused(
                    "StateService", "init", ifc.LOCK_HELD,
                    f"the init lock is held by {held!r}; "
                    + _MANUAL_LOCK_STEP.format(path=path)) from None
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(body)
            except OSError as exc:
                path.unlink(missing_ok=True)
                raise ifc.InterfaceRefused("StateService", "init",
                                           ifc.SPOOL_UNREADABLE,
                                           f"{type(exc).__name__}: {exc}") from None
            self._taken = True
            self.lock = InitLock(holder=self.holder, path=str(path),
                                 at=_now(self.now))
            return self.lock
        except BaseException:
            self._governor.release()
            self._governor = None
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            if self._taken:
                try:
                    lock_path(self.state_root).unlink()
                except FileNotFoundError:
                    pass
        finally:
            self._taken = False
            if self._governor is not None:
                self._governor.release()
                self._governor = None
        return False
