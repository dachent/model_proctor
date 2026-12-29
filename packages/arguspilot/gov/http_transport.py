#!/usr/bin/env python3
"""http_transport — the one shipped transport a code host is given (S5, TRK-2).

`bar/hosts.py` reaches a platform through a callable
`(method, url, headers, body) -> Reply`; this is the production one, and it is
what the `kimi-code` family builds when its block names no transport of its own.

What it holds:

  * **https only.** A URL whose scheme is not `https` is refused before any
    socket is opened, so a bearer meant for an API is never handed to an
    `http://` address, and the hosts' own address check still stands above this.
  * **the platform's certificate is checked.** The default context is
    `ssl.create_default_context()`: `CERT_REQUIRED`, host name checked; nothing
    here disables verification or pins a bundle of its own.
  * **no redirect is followed.** A 3xx is answered as it stands -- the `Reply`
    carries its status -- so a `Location` to another origin is never contacted
    and never sees the headers of this request.
  * **one deadline for the whole exchange.** `http.client`'s own timeout counts
    per socket operation, so a server dripping one byte every twenty seconds would
    hold a tick for hours. Here the budget is a wall-clock deadline over connect,
    send and the whole body; the body is read in pieces, the clock is checked
    before each one, and what is left of the budget is the socket's own timeout --
    so the exchange ends at the deadline whatever the server does.
  * **a bounded answer.** A body past its limit is a refusal rather than a slice
    that would read as a shorter, valid answer.

Stdlib only, Python 3.10. No test here reaches a network: the loopback server a
test starts answers on `http://` and is never contacted (the scheme is refused),
and the redirect rule is shown through the transport's own connection seam.
"""
import http.client
import ssl
import sys
import time
from urllib.parse import urlsplit

_HERE = __import__("os").path.dirname(__import__("os").path.abspath(__file__))
_PKG = __import__("os").path.dirname(_HERE)
if _PKG not in sys.path:
    sys.path.insert(0, _PKG)

from bar import hosts  # noqa: E402  (the Reply a host reads, one shape)

INTERFACE = "HTTPTransport"
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_LIMIT_BYTES = 8 * 1024 * 1024
SCHEME = "https"
#: One piece of the body: small enough that the clock is checked often.
CHUNK = 64 * 1024
#: A socket call never gets less than this, so a rounding never means "no wait".
FLOOR_S = 0.001


class Refused(RuntimeError):
    """A request this transport will not make, or an answer it will not read."""

    def __init__(self, call, detail):
        self.call = call
        self.detail = detail
        super().__init__("%s refused: %s" % (call, detail))


def _parts(url):
    parts = urlsplit(str(url or ""))
    if parts.scheme != SCHEME:
        raise Refused("call", "only %s is contacted here, not %r"
                      % (SCHEME, parts.scheme or "no scheme"))
    if not parts.hostname:
        raise Refused("call", "the address names no host")
    return parts


def _connect(parts, timeout):
    """The one connection this transport opens: TCP + TLS, the platform's own cert."""
    context = ssl.create_default_context()
    return http.client.HTTPSConnection(parts.hostname, parts.port or 443,
                                       timeout=timeout, context=context)


class HTTPTransport:
    """`(method, url, headers, body) -> hosts.Reply`, https only, no redirects."""

    def __init__(self, timeout=DEFAULT_TIMEOUT_S, limit=DEFAULT_LIMIT_BYTES,
                 connect=None):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
                or timeout <= 0:
            raise Refused("start", "timeout is a positive number of seconds")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise Refused("start", "limit is a positive number of bytes")
        self.timeout = float(timeout)
        self.limit = int(limit)
        #: the connection factory; the default is the TLS one, and a test may
        #: hand in its own to show what is and is not sent
        self._connect = connect or _connect

    def __call__(self, method, url, headers, body=None):
        parts = _parts(url)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        sent = tuple(headers or ())
        deadline = time.monotonic() + self.timeout
        connection = self._connect(parts, self._left(deadline))
        try:
            self._arm(connection, deadline)
            connection.request(str(method), target, body=body,
                               headers=dict(sent))
            self._arm(connection, deadline)
            answer = connection.getresponse()
            data = self._body(answer, connection, deadline)
            return hosts.Reply(int(answer.status), data,
                               tuple(answer.getheaders()))
        except Refused:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise Refused("call", "the exchange failed (%s)"
                          % type(exc).__name__) from None
        finally:
            try:
                connection.close()
            except Exception:                  # noqa: BLE001 - already closed
                pass

    def _left(self, deadline):
        """What is left of the budget, or a refusal at the deadline."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refused("call", "the exchange did not finish within %gs: the "
                                  "budget is the whole call, not one operation"
                          % (self.timeout,))
        return max(remaining, FLOOR_S)

    @staticmethod
    def _arm(connection, deadline):
        """Give the socket what is left: the next call cannot outlive the budget."""
        sock = getattr(connection, "sock", None)
        if sock is None:
            return
        try:
            sock.settimeout(max(deadline - time.monotonic(), FLOOR_S))
        except OSError:
            return None

    def _body(self, answer, connection, deadline):
        """The whole body, read in pieces, the clock checked before each one."""
        data = b""
        while True:
            self._arm(connection, deadline)
            piece = answer.read(min(CHUNK, self.limit + 1 - len(data)))
            if not piece:
                return data
            data += piece
            if len(data) > self.limit:
                raise Refused("call", "the answer is past %d bytes and is not "
                                      "read as a shorter one" % self.limit)
            self._left(deadline)


def build(**options):
    """A transport for a config that names none (`adapters.HTTP`)."""
    return HTTPTransport(**options)
