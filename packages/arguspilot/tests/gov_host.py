#!/usr/bin/env python3
"""gov_host — the strict fake host, in this process, for the scenario machine.

`fake_host.FakeHost` is the host's own behaviour reached over loopback HTTP: one
server per test, one thread per request. A scenario machine runs hundreds of
sequences of several steps each, so it reaches the same object **directly**: its
own router (`_route`), its own answer path (`_dispatch` and `_handle`) and its
own table checks, with a stand-in for the HTTP handler that only captures the
answer. Every request is therefore checked exactly as the served host checks it,
and a sequence costs no socket.

The host also lives as long as the machine's world: a governor restarted inside
one sequence finds the same sessions, the same server id (until a restart is
asked for) and the same queues.

Nothing here is a second host: the sessions, the turns, the prompt ids, the
listing pages, the outage and the lost replies are `FakeHost`'s own fields.

Stdlib only, Python 3.10.
"""
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import fake_host  # noqa: E402
import session_host  # noqa: E402
from urllib.parse import parse_qs, urlsplit  # noqa: E402


class _Capture:
    """What `_dispatch` writes to: a handler's own five methods, and no socket."""

    protocol_version = "HTTP/1.1"

    def __init__(self, method, headers):
        self.command = method
        self.headers = headers
        self.status = 0
        self.sent = []
        self.payload = b""
        self.close_connection = False

        class _Writer:
            def __init__(self, owner):
                self.owner = owner

            def write(self, data):
                self.owner.payload += bytes(data)

            def flush(self):
                return None

        self.wfile = _Writer(self)

    def send_response(self, status, *args):
        self.status = status

    def send_header(self, *args):
        self.sent.append(args)

    def end_headers(self):
        return None

    def _body(self):
        if not self.payload:
            return {}
        import json
        try:
            return json.loads(self.payload.decode("utf-8", "replace"))
        except ValueError:
            return {}


class InProcessHost(fake_host.FakeHost):
    """The strict fake host with no server: the same object, reached directly."""

    def __init__(self, **options):
        super().__init__(**options)
        self.prompts_sent = []          # (session id, prompt id), in order
        self.calls = []                 # route names, in order
        self.restarts = 0

    # -- lifecycle: nothing is started, nothing is stopped ------------------
    def start(self):
        return self

    def stop(self):
        return None

    def restart(self, server_id=None):
        """A host restart: a new `server_id`, the same sessions and queues."""
        self.server_id = server_id or ("srv-%d" % (self.restarts + 1))
        self.restarts += 1
        return self.server_id

    restarts = 0

    # -- one request, as `_serve` would have taken it ------------------------
    def call(self, method, target, body, headers):
        """(status, envelope) for one request, checked as the served host checks."""
        parsed = urlsplit(target)
        query = {key: values[0] for key, values in
                 parse_qs(parsed.query).items()}
        bearer = (headers or {}).get("Authorization") or ""
        name, match, row = self._route(method, parsed.path)
        self.calls.append(name)
        if name == "prompt" and match.get("session_id"):
            self.prompts_sent.append((match["session_id"],
                                      match.get("prompt_id")))
        capture = _Capture(method, headers or {})
        try:
            self._dispatch(capture, name, match, row, body, query, bearer)
        except fake_host._Drop:
            return session_host._Answer(0)
        if capture.status in (0, None):
            return session_host._Answer(0)
        return session_host._Answer(capture.status, capture._body())

    def transport(self):
        return _Transport(self)


class _Transport:
    """The `SessionHost` transport seam, answered by the in-process host."""

    def __init__(self, host):
        self.host = host

    def __call__(self, instance, method, target, body, headers):
        return self.host.call(method, target, body, headers)


def build(server_id="srv-fake", token="tok-fake-0123456789",
          host_version="2.11.0"):
    return InProcessHost(server_id=server_id, token=token,
                         host_version=host_version)
