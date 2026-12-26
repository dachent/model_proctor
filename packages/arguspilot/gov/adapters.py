#!/usr/bin/env python3
"""adapters — the one closed table of adapters, by the name in the config (B14).

The config names one family; this module builds the tracker, the code host and
the session host for it. A name that is not in the table, or no name at all, is
a refusal to start: the governor never guesses an adapter, and it never builds a
bare one silently.

| family | tracker | code host | session host |
|---|---|---|---|
| `fake` | the repository's strict fake | the repository's strict fake | S7a-A's fake host behind the real adapter |
| `kimi-code` | not built yet (S-PLN) | not built yet (S5) | the real host adapter (SES-1) |

`fake` is the test family, named as one: the governor's tests drive the *shipped*
start-up path with it, so the wiring under test is the wiring that runs. The
`kimi-code` family is the production shape, and the two adapters it needs do not
exist yet — building it refuses with `not_implemented`, naming the steps, which
is what the report records as PARTIAL rather than pretending.

Stdlib only, Python 3.10.
"""
import os
import sys
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_PKG = os.path.dirname(_HERE)
_CORE = os.path.join(_REPO, "core")
_TESTS = os.path.join(_PKG, "tests")
_CORE_TESTS = os.path.join(_CORE, "tests")
for _path in (_CORE, _HERE, _PKG, _TESTS, _CORE_TESTS):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import interfaces as ifc  # noqa: E402

INTERFACE = "Adapters"
#: The families this build knows; a config names one of them.
TABLE = ("fake", "kimi-code")
#: What the real family still lacks, by step — quoted in the refusal and the report.
MISSING = {"kimi-code": ("tracker: S-PLN", "code_host: S5")}


class AdapterRefused(RuntimeError):
    """A family this build will not build."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


class Adapters(NamedTuple):
    """The three adapters of one family; any may be None when it is not built."""

    family: str
    tracker: Optional[object]
    code_host: Optional[object]
    session_host: Optional[object]

    def as_dict(self):
        return {"family": self.family,
                "tracker": None if self.tracker is None else
                type(self.tracker).__name__,
                "code_host": None if self.code_host is None else
                type(self.code_host).__name__,
                "session_host": None if self.session_host is None else
                type(self.session_host).__name__}


def build(family, *, conn=None, leases=None, config=None, wait=None):
    """Build one family; unknown, absent or unbuildable refuses by name."""
    if family is None or (isinstance(family, str) and not family.strip()):
        raise AdapterRefused("build", ifc.ARGUMENT_MISSING,
                             "the config names no adapter family; known: %s"
                             % (list(TABLE),))
    if not isinstance(family, str) or family not in TABLE:
        raise AdapterRefused("build", ifc.ADAPTER_UNKNOWN,
                             "%r is not an adapter family; known: %s"
                             % (family, list(TABLE)))
    builder = {"fake": _fake, "kimi-code": _kimi_code}[family]
    return builder(conn=conn, leases=leases, config=config or {}, wait=wait)


def _fake(*, conn=None, leases=None, config=None, wait=None):
    """The test family: the shipped wiring over the repository's own doubles.

    The fake host is S7a-A's loopback server; the adapter speaks to it through
    the shipped `HTTPTransport`, so the path under test is the shipped one.

    Two optional keys let a *process* of its own be the test's world (S7b-2's
    finding: a governor that starts its own host cannot be driven from outside
    its process, and a tracker in its memory dies with it):

    * `fake_host`: a folder holding one host instance record and its
      `server.token` (`host_instances`' own shape). The adapter then speaks to
      that already-serving host through the shipped instance reader — the
      session aliveness check is the record's own pid — and starts nothing.
    * `fake_tracker`: a path to the file tracker (`tests/durable_tracker.py`),
      so comments and intent keys survive a governor's exit and a page is looked
      up before it is written twice.

    `host_ttl_seconds` (optional) is the session lease a start takes; a smoke
    that suspends a governor for longer than its lease sets it short. With the
    three keys absent the family is exactly what it was: a host in this process
    and a tracker in this memory.
    """
    import adapter_doubles
    import fake_host
    import host_instances
    import session_host

    external = config.get("fake_host")
    token = "tok-fake-0123456789"
    fake = None
    instance = None
    if external:
        folder = os.path.abspath(str(external))
        instances = host_instances.HostInstances(
            root=folder, token_path=os.path.join(folder, "server.token"))
    else:
        fake = fake_host.FakeHost(server_id=config.get("instance_id") or "srv-fake",
                                  host_version="2.11.0", token=token)
        fake.start()
        instance = host_instances.Instance(
            server_id=fake.server_id if hasattr(fake, "server_id") else "srv-fake",
            host="127.0.0.1", port=fake.port, pid=os.getpid(),
            token=token, host_version="2.11.0", started_at=0.0,
            path="<memory>")

        class Fixed:
            def read(self):
                return instance

            def alive(self, one):
                return True

        instances = Fixed()

    adapter = session_host.SessionHost(
        instances, transport=session_host.HTTPTransport(), conn=conn,
        slots=getattr(session_host, "SlotGate")(leases) if leases is not None
        else None, pages=config.get("host_pages"),
        wait=wait or (lambda seconds: None),
        **({"ttl_seconds": float(config["host_ttl_seconds"])}
           if config.get("host_ttl_seconds") is not None else {}))
    adapter.fake = fake
    adapter.instance = instance
    tracker_path = config.get("fake_tracker")
    if tracker_path:
        import durable_tracker
        tracker = durable_tracker.JsonTracker(os.path.abspath(str(tracker_path)))
    else:
        tracker = adapter_doubles.StrictTracker()
    return Adapters("fake", tracker,
                    adapter_doubles.StrictCodeHost(), adapter)


def _kimi_code(*, conn=None, leases=None, config=None, wait=None):
    """The production shape: the real session host, and two adapters not built."""
    import host_instances
    import session_host

    adapter = session_host.SessionHost(
        host_instances.HostInstances(), conn=conn,
        slots=session_host.SlotGate(leases) if leases is not None else None,
        wait=wait)
    raise AdapterRefused(
        "build", ifc.NOT_IMPLEMENTED,
        "the kimi-code family has no %s; until they exist this family cannot "
        "dispatch" % (", ".join(MISSING["kimi-code"]),))
