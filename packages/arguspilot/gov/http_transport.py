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
  * **a time limit and a bounded answer.** One connect/read budget for the whole
    exchange, and a body past its limit is a refusal rather than a slice that
    would read as a shorter, valid answer.

Stdlib only, Python 3.10. No test here reaches a network: the loopback server a
test starts answers on `http://` and is never contacted (the scheme is refused),
and the redirect rule is shown through the transport's own connection seam.
"""
import http.client
import ssl
import sys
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
        connection = self._connect(parts, self.timeout)
        try:
            connection.request(str(method), target, body=body,
                               headers=dict(sent))
            answer = connection.getresponse()
            data = answer.read(self.limit + 1)
            if len(data) > self.limit:
                raise Refused("call", "the answer is past %d bytes and is not "
                                      "read as a shorter one" % self.limit)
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


def build(**options):
    """A transport for a config that names none (`adapters.HTTP`)."""
    return HTTPTransport(**options)
