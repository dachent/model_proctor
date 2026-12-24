#!/usr/bin/env python3
"""host_instances — the running Kimi Code host, as its own files publish it.

The host writes one JSON file per instance under `~/.kimi-code/server/instances/`
(the path the S3 receipt read; this module is its one reader). A file carries:

| key | what it is |
|---|---|
| `instance_id` | the id of the running host; it changes when the host restarts |
| `pid` | the Windows process id of the host |
| `created_at` | that process's creation time, 100 ns ticks, as `core/interfaces.py:206` reads it |
| `port` | the loopback port its session API listens on |
| `version` | the host version, as the host reports it |
| `token` | the bearer the API wants; read, used in a header, never stored |
| `started_at` | the host's own start time (UTC, the one spelling) |

**Alive is the pid plus its creation time (4.3a item 6).** A number that has been
reused is another process, so a file whose creation time does not match the
running process is a dead instance, not a live one. A creation time that cannot
be read is unreadable, and unreadable is never alive.

**One retry on a failed read**, and no more: a file that cannot be read twice is
refused (`check_refused`) and never reads as "no instance". A directory with no
instance file is `key_lookup_missing`; files whose processes are all gone are
`adapter_unknown` (the host is unreachable); two live instances are
`check_refused`, because a call sent to the wrong one is worse than no call.

**The bearer is never kept.** `Instance.token` is `repr=False`, `masked()` is what
any record or message carries, and no refusal detail in this module can hold it.
Refusal codes are the closed list of `core/interfaces.py`.
"""
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import interfaces as ifc  # noqa: E402

INTERFACE = "host_instances"
#: The host's own directory; a test passes its own root and never this one.
DEFAULT_ROOT = Path.home() / ".kimi-code" / "server" / "instances"
REQUIRED = ("instance_id", "pid", "created_at", "port")
OPTIONAL = ("version", "token", "started_at")


class HostRefused(RuntimeError):
    """A refusal whose code is one of the closed list.

    `interface` names the module that refused, so the adapter's refusals read
    as `session_host.<call>` and the reader's as `host_instances.<call>`.
    """

    def __init__(self, call, code, detail=None, interface=INTERFACE):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        self.interface = interface
        super().__init__(f"{interface}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


class _Unreadable(Exception):
    """One read failed; the caller retries once and then refuses."""


@dataclass(frozen=True)
class Instance:
    """One published host instance. `token` never prints and never leaves."""

    instance_id: str
    pid: int
    created_at: str
    port: int
    version: str = ""
    token: str = field(default="", repr=False)
    path: str = ""
    started_at: str = ""

    def masked(self):
        """What a record, a row or a message may carry: no bearer, ever."""
        return {"instance_id": self.instance_id, "pid": self.pid,
                "port": self.port, "version": self.version,
                "started_at": self.started_at, "path": self.path}


def _text(value):
    return isinstance(value, str) and value.strip() != ""


def _parse(path):
    """One instance file, or `_Unreadable` naming what is wrong with it."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _Unreadable(f"{path.name}: {type(exc).__name__}") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise _Unreadable(f"{path.name}: not JSON") from None
    if not isinstance(data, dict):
        raise _Unreadable(f"{path.name}: not an object")
    for key in REQUIRED:
        if key not in data:
            raise _Unreadable(f"{path.name}: no {key}")
    for key in ("instance_id", "created_at"):
        if not _text(data[key]):
            raise _Unreadable(f"{path.name}: {key} is not a name")
    for key in ("pid", "port"):
        if isinstance(data[key], bool) or not isinstance(data[key], int):
            raise _Unreadable(f"{path.name}: {key} is not a number")
    if not 1 <= data["port"] <= 65535:
        raise _Unreadable(f"{path.name}: port outside 1..65535")
    if data["pid"] <= 0:
        raise _Unreadable(f"{path.name}: pid is not a process id")
    for key in OPTIONAL:
        if key in data and not isinstance(data[key], str):
            raise _Unreadable(f"{path.name}: {key} is not text")
    return Instance(instance_id=data["instance_id"], pid=data["pid"],
                    created_at=data["created_at"], port=data["port"],
                    version=data.get("version") or "",
                    token=data.get("token") or "",
                    path=str(path), started_at=data.get("started_at") or "")


def alive(instance, creation_time=None):
    """The recorded process is still that process (4.3a item 6).

    A creation time that cannot be read is never alive: unreadable is not a
    guess in either direction, and a dead host must not look like a live one.
    """
    reader = creation_time or ifc.process_creation_time
    seen = reader(instance.pid)
    if seen is None:
        return False
    return seen == instance.created_at


class HostInstances:
    """The instance files under one root; one retry on a failed read."""

    def __init__(self, root=None, retry=None, creation_time=None):
        self.root = Path(root) if root is not None else DEFAULT_ROOT
        self._retry = retry
        self._creation_time = creation_time

    def alive(self, instance):
        return alive(instance, self._creation_time)

    def read(self):
        """The one live instance; refuses rather than guessing."""
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._scan()
            except _Unreadable as exc:
                if attempt > 1:
                    raise HostRefused("read", ifc.CHECK_REFUSED,
                                      f"{exc}; two reads failed, so the "
                                      f"instance is refused, not empty") \
                        from None
                if self._retry is not None:
                    self._retry()

    def _scan(self):
        if not self.root.is_dir():
            raise HostRefused("read", ifc.KEY_LOOKUP_MISSING,
                              f"no instance directory at {self.root}")
        files = sorted(self.root.glob("*.json"))
        if not files:
            raise HostRefused("read", ifc.KEY_LOOKUP_MISSING,
                              "the instance directory holds no instance")
        published, dead = [], []
        for path in files:
            instance = _parse(path)
            if self.alive(instance):
                published.append(instance)
            else:
                dead.append(instance.instance_id)
        if not published:
            raise HostRefused("read", ifc.ADAPTER_UNKNOWN,
                              f"no running instance among {len(files)} "
                              f"published file(s)")
        if len(published) > 1:
            raise HostRefused(
                "read", ifc.CHECK_REFUSED,
                "two live instances published ("
                + ", ".join(sorted(one.instance_id for one in published))
                + "); a call to the wrong one is worse than no call")
        return published[0]

    def find(self, instance_id):
        """One published instance by id, alive or not; `key_lookup_missing`."""
        for path in sorted(self.root.glob("*.json")):
            try:
                instance = _parse(path)
            except _Unreadable as exc:
                raise HostRefused("find", ifc.CHECK_REFUSED, str(exc)) from None
            if instance.instance_id == instance_id:
                return instance
        raise HostRefused("find", ifc.KEY_LOOKUP_MISSING,
                          f"no instance file names {instance_id!r}")
