#!/usr/bin/env python3
"""host_instances — the running Kimi Code host, as its own files publish it.

The host writes one JSON file per instance under `~/.kimi-code/server/instances/`
and keeps its bearer in `~/.kimi-code/server.token` (the S3 receipt read both;
`kimihost.py` does the same). A file carries:

| key | what it is |
|---|---|
| `server_id` | the id of the running host; it changes when the host restarts |
| `host_version` | the host's own version (the API document is its `/openapi.json`) |
| `product` | `kimi-code-desktop` for the host this adapter speaks to |
| `host`, `port` | where its local REST API listens |
| `pid` | the Windows process id of the host |
| `started_at` | the host's own start time, epoch milliseconds |
| `heartbeat_at` | the host's last heartbeat, epoch milliseconds |

**The live record is chosen the way the host's own selector does it** (S3): empty
files and `.tmp` files are skipped, a file that cannot be read is skipped and
named, a record of another product is skipped, and among the rest the one with
the highest `heartbeat_at` whose pid is still running is the host. Unreadable is
never alive: a pid that cannot be observed is not "probably fine". A directory
with no record at all is `key_lookup_missing`; a directory whose records are all
dead is `adapter_unknown` (the host is not running).

**The bearer is read stripped, at use time, from the token file** and never
kept: `Instance.token` is `repr=False`, `masked()` is what a record carries, and
no refusal in this module can hold it. Python 3.10, standard library only.
"""
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import interfaces as ifc  # noqa: E402
import lease_store  # noqa: E402

INTERFACE = "host_instances"
DEFAULT_HOME = Path.home() / ".kimi-code"
DEFAULT_ROOT = DEFAULT_HOME / "server" / "instances"
DEFAULT_TOKEN = DEFAULT_HOME / "server.token"
PRODUCT = "kimi-code-desktop"
REQUIRED = ("server_id", "host", "port", "pid")
#: A record whose heartbeat is older than this is a leftover, not the host. The
#: host's cadence is not in its own description (UNKNOWN), so this is a wide
#: bound: it only drops records of hosts that have been gone for a long time.
HEARTBEAT_MAX_S = 6 * 60 * 60


class HostRefused(RuntimeError):
    """A refusal whose code is one of the closed list.

    `interface` names the module that refused, so the adapter's refusals read as
    `session_host.<call>` and the reader's as `host_instances.<call>`.
    """

    def __init__(self, call, code, detail=None, interface=INTERFACE):
        if code not in ifc.CODES:
            raise ValueError(f"{code!r} is not a documented refusal code")
        self.call = str(call)
        self.code = code
        self.detail = detail
        self.interface = interface
        self.status = None
        self.host_code = None
        super().__init__(f"{interface}.{call} refused: {code}"
                         + (f": {detail}" if detail else ""))


@dataclass(frozen=True)
class Instance:
    """One published host instance. `token` never prints and never leaves."""

    server_id: str
    host: str
    port: int
    pid: int
    token: str = field(default="", repr=False)
    host_version: str = ""
    product: str = PRODUCT
    started_at: float = None
    heartbeat_at: float = None
    path: str = ""

    @property
    def instance_id(self):
        return self.server_id

    def masked(self):
        """What a record, a row or a message may carry: no bearer, ever."""
        return {"server_id": self.server_id, "host": self.host,
                "port": self.port, "pid": self.pid,
                "host_version": self.host_version, "product": self.product,
                "started_at": self.started_at,
                "heartbeat_at": self.heartbeat_at, "path": self.path}


def _number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _parse(path):
    """One instance record, or a reason it is skipped."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"{path.name}: {type(exc).__name__}"
    if not raw.strip():
        return None, f"{path.name}: empty"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None, f"{path.name}: not JSON"
    if not isinstance(data, dict):
        return None, f"{path.name}: not an object"
    product = data.get("product")
    if product is not None and product != PRODUCT:
        return None, f"{path.name}: product {product!r}"
    for key in REQUIRED:
        if key not in data:
            return None, f"{path.name}: no {key}"
    for key in ("server_id", "host"):
        if not isinstance(data[key], str) or not data[key].strip():
            return None, f"{path.name}: {key} is not a name"
    for key in ("port", "pid"):
        if isinstance(data[key], bool) or not isinstance(data[key], int):
            return None, f"{path.name}: {key} is not a number"
    if not 1 <= data["port"] <= 65535:
        return None, f"{path.name}: port outside 1..65535"
    if data["pid"] <= 0:
        return None, f"{path.name}: pid is not a process id"
    for key in ("started_at", "heartbeat_at"):
        if key in data and data[key] is not None and not _number(data[key]):
            return None, f"{path.name}: {key} is not a number"
    return Instance(
        server_id=data["server_id"], host=data["host"], port=data["port"],
        pid=data["pid"], host_version=str(data.get("host_version") or ""),
        product=product or PRODUCT,
        started_at=data.get("started_at"), heartbeat_at=data.get("heartbeat_at"),
        path=str(path)), None


def read_token(path):
    """The bearer, stripped; empty text when the file is missing or blank."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    return text.strip()


class HostInstances:
    """The instance records under one root, and the bearer beside them."""

    def __init__(self, root=None, token_path=None, retry=None,
                 running=None, now=None):
        self.root = Path(root) if root is not None else DEFAULT_ROOT
        self.token_path = Path(token_path) if token_path is not None \
            else DEFAULT_TOKEN
        self._retry = retry
        self._running = running or lease_store._running
        self._now = now or time.time
        self.skipped = []

    def token(self):
        return read_token(self.token_path)

    def alive(self, instance):
        return self._running(instance.pid) is True

    def read(self):
        """The live record, with its bearer; refuses rather than guessing."""
        if not self.root.is_dir():
            raise HostRefused("read", ifc.KEY_LOOKUP_MISSING,
                              f"no instance directory at {self.root}")
        self.skipped = []
        candidates = []
        files = [one for one in sorted(self.root.glob("*.json"))
                 if not one.name.endswith(".tmp")]
        if not files:
            raise HostRefused("read", ifc.KEY_LOOKUP_MISSING,
                              "the instance directory holds no record")
        now = self._now()
        for path in files:
            instance, why = _parse(path)
            if instance is None:
                self.skipped.append(why)
                continue
            if not self.alive(instance):
                self.skipped.append(f"{path.name}: its process is not running")
                continue
            beat = instance.heartbeat_at
            if _number(beat) and beat / 1000.0 < now - HEARTBEAT_MAX_S:
                self.skipped.append(f"{path.name}: its heartbeat is old")
                continue
            candidates.append(instance)
        if not candidates:
            raise HostRefused(
                "read", ifc.ADAPTER_UNKNOWN,
                "no running host among %d record(s)" % len(files))
        candidates.sort(key=lambda one: (one.heartbeat_at or 0), reverse=True)
        best = candidates[0]
        if len(candidates) > 1 and (candidates[1].heartbeat_at or 0) == \
                (best.heartbeat_at or 0):
            raise HostRefused(
                "read", ifc.CHECK_REFUSED,
                "two live records carry one heartbeat; a call to the wrong "
                "host is worse than no call")
        for other in candidates[1:]:
            self.skipped.append(f"{other.path}: a newer record was chosen")
        return Instance(**{**best.__dict__, "token": self.token()})

    def find(self, server_id):
        """One published record by `server_id`, alive or not."""
        for path in sorted(self.root.glob("*.json")):
            instance, why = _parse(path)
            if instance is None:
                continue
            if instance.server_id == server_id:
                return Instance(**{**instance.__dict__, "token": self.token()})
        raise HostRefused("find", ifc.KEY_LOOKUP_MISSING,
                          f"no record names {server_id!r}")
