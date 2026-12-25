#!/usr/bin/env python3
"""file_doubles — the strict tracker with its state in one file (S7b).

`adapter_doubles.StrictTracker` keeps the ticket, the comments and the intent
keys in its own process. That is right for a unit test and wrong for a smoke
case: a governor that is stopped, restored from a backup and started again is a
**second process**, and the remote it wrote to before the restore has to still
hold that write — otherwise "no duplicate remote write" cannot be told from "the
remote forgot", and the LED-4 lookup has nothing to find.

So this is the same tracker, same calls, same refusals: every call loads the
state from one JSON file, runs the strict tracker's own method, and writes the
state back under a lock beside the file (a create-exclusive lock file with a
wait and a stale-lock break, so a killed process cannot wedge the world). The
file is replaced through a temporary name and `os.replace`, so a reader never
sees half a state.

Two processes may use one file at once: each call is one read-modify-write under
the lock, so one process sees the other's writes at its next call. Nothing here
is a second tracker: the behaviour, the seeded tickets and the refusals are
`StrictTracker`'s own.

Stdlib only, Python 3.10.
"""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = Path(_HERE).parents[2] / "core"
for _path in (str(_CORE), str(_CORE / "tests"), _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402

LOCK_SUFFIX = ".lock"
TEMP_SUFFIX = ".tmp"
#: How long one call waits for the other process, and when a lock is stale.
WAIT_SECONDS = 30.0
STALE_SECONDS = 120.0


class FileRefused(RuntimeError):
    """The state file cannot be read or written."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _view(view, kind):
    """One interface view as plain data, with its kind, and back again."""
    if view is None:
        return None
    fields = {name: getattr(view, name) for name in view.__dataclass_fields__}
    return {"kind": kind, "fields": fields}


def _unview(body, table):
    if body is None:
        return None
    return table[body["kind"]](**body["fields"])


def _ticket(view):
    return _view(view, "ticket")


def _comment(view):
    return _view(view, "comment")


def _plan(view):
    return _view(view, "plan")


def _found(view):
    return _view(view, "found")


def _ticket_of(body):
    return _unview(body, {"ticket": ifc.TicketView})


def _comment_of(body):
    return _unview(body, {"comment": ifc.Comment})


def _plan_of(body):
    return _unview(body, {"plan": ifc.PlanView})


def _found_of(body):
    return _unview(body, {"found": ifc.Found})


class _Lock:
    """One create-exclusive lock file, with a wait and a stale break."""

    def __init__(self, path, wait=WAIT_SECONDS, stale=STALE_SECONDS):
        self.path = Path(path)
        self.wait = wait
        self.stale = stale
        self.held = False

    def __enter__(self):
        deadline = time.monotonic() + self.wait
        while True:
            try:
                os.close(os.open(str(self.path),
                                 os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                self.held = True
                return self
            except FileExistsError:
                pass
            except OSError as exc:
                raise FileRefused("lock", ifc.SCHEMA_REFUSED,
                                  "the lock cannot be taken: %s: %s"
                                  % (type(exc).__name__, exc)) from None
            try:
                if time.time() - self.path.stat().st_mtime > self.stale:
                    self.path.unlink()          # a killed holder's leftover
                    continue
            except OSError:
                continue
            if time.monotonic() > deadline:
                raise FileRefused(
                    "lock", ifc.LOCK_HELD,
                    "the state file's lock is held by another process")
            time.sleep(0.005)

    def __exit__(self, *exc):
        if self.held:
            try:
                self.path.unlink()
            except OSError:
                pass
            self.held = False
        return False


class FileTracker(adapter_doubles.StrictTracker):
    """`StrictTracker`, keeping its whole state in one file for every process."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        super().__init__()
        if self.path.exists():
            self._read()
        else:
            self._write()

    # -- the file ---------------------------------------------------------
    def _read(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise FileRefused("read", ifc.SCHEMA_REFUSED,
                              "the state file cannot be read: %s: %s"
                              % (type(exc).__name__, exc)) from None
        try:
            self.tickets = {key: _ticket_of(body) for key, body
                            in raw["tickets"].items()}
            self.comments = {key: [_comment_of(one) for one in rows]
                             for key, rows in raw["comments"].items()}
            self.plans = {key: _plan_of(body) for key, body
                          in raw["plans"].items()}
            self.fields = {(one["key"], one["field"]): dict(one["value"])
                           for one in raw["fields"]}
            self.fields_by_key = {key: tuple(value) for key, value
                                  in raw["fields_by_key"].items()}
            self.keys = {key: _found_of(body) for key, body
                         in raw["keys"].items()}
            self._comment = int(raw["comment"])
            self._plan_writes = int(raw["plan_writes"])
        except (KeyError, TypeError, AttributeError) as exc:
            raise FileRefused(
                "read", ifc.SCHEMA_REFUSED,
                "the state file is not this tracker's: %r" % (exc,)) from None

    def _write(self):
        state = {
            "tickets": {key: _ticket(one) for key, one in self.tickets.items()},
            "comments": {key: [_comment(one) for one in rows]
                         for key, rows in self.comments.items()},
            "plans": {key: _plan(one) for key, one in self.plans.items()},
            "fields": [{"key": key, "field": field, "value": dict(value)}
                       for (key, field), value in self.fields.items()],
            "fields_by_key": {key: list(value) for key, value
                              in self.fields_by_key.items()},
            "keys": {key: _found(one) for key, one in self.keys.items()},
            "comment": self._comment,
            "plan_writes": self._plan_writes,
        }
        text = json.dumps(state, sort_keys=True, indent=1)
        temporary = Path(str(self.path) + TEMP_SUFFIX)
        try:
            temporary.write_text(text, encoding="utf-8")
            os.replace(str(temporary), str(self.path))
        except OSError as exc:
            raise FileRefused("write", ifc.SCHEMA_REFUSED,
                              "the state file cannot be written: %s: %s"
                              % (type(exc).__name__, exc)) from None

    def _call(self, name, args, kwargs):
        with _Lock(Path(str(self.path) + LOCK_SUFFIX)):
            self._read()
            try:
                result = getattr(adapter_doubles.StrictTracker, name)(
                    self, *args, **kwargs)
                self._enrich(name, args)
                return result
            finally:
                self._write()

    def _enrich(self, name, args):
        """The content hash a lookup must carry for LED-4 to settle (S7b).

        `remote_writes` stores the hash of the body **with its key line** and
        refuses to call a found object this write's unless the lookup's hash
        matches; the strict tracker keeps no hash at all, so a restored store
        could never settle — only stay in doubt forever. A real adapter answers
        `Found.body_hash`; so does this one, from the body it stored.
        """
        if name != "comment":
            return
        _key, body, intent_key = args
        found = self.keys.get(intent_key)
        if found is None or found.kind != "comment" or found.body_hash:
            return
        digest = hashlib.sha256((body or "").encode("utf-8")).hexdigest()
        self.keys[intent_key] = ifc.Found(found.key, found.remote_id,
                                          found.kind, body_hash=digest)

    # -- the interface, one call at a time --------------------------------
    def contract_seed(self):
        return adapter_doubles.StrictTracker.contract_seed(self)

    def read_ticket(self, key):
        return self._call("read_ticket", (key,), {})

    def list_ready(self, query):
        return self._call("list_ready", (query,), {})

    def read_settings(self):
        return self._call("read_settings", (), {})

    def set_field(self, key, field, value, expected_version, intent_key):
        return self._call("set_field",
                          (key, field, value, expected_version, intent_key), {})

    def read_field(self, key, field):
        return self._call("read_field", (key, field), {})

    def comment(self, key, body, intent_key):
        return self._call("comment", (key, body, intent_key), {})

    def transition(self, key, state, source_id, intent_key):
        return self._call("transition", (key, state, source_id, intent_key), {})

    def lookup_by_key(self, intent_key):
        return self._call("lookup_by_key", (intent_key,), {})

    def read_comments(self, key):
        return self._call("read_comments", (key,), {})

    def publish_plan(self, key, plan, expected_version, intent_key):
        return self._call("publish_plan",
                          (key, plan, expected_version, intent_key), {})

    def read_plan(self, key):
        return self._call("read_plan", (key,), {})

    def validate_delivery(self, key, expected):
        return self._call("validate_delivery", (key, expected), {})
