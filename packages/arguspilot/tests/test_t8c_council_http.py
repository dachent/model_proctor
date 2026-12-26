#!/usr/bin/env python3
"""T8-C item 10 — COU-2: one completed HTTP exchange, over a real socket.

The plan's row: "the runner records the artifact hashes each reviewer was sent
and its model and route as returned by the provider", and the council's transport
section ("a real provider's error or an encoding shape has no rule exercised").
Every council test so far replays a recorded opener or routes to a worker; this
one opens a local HTTP server and completes the exchange, twice:

  * an error answer (a 500 with a JSON body): `http_post_json` returns the status
    and the body, so the caller judges it — it is never a silent pass;
  * an encoding shape (a 200 whose body is UTF-16 JSON under its own charset):
    the bytes are returned whole and the reader's own UTF-8 decode refuses them,
    named, rather than a mojibake verdict.

No network leaves this machine: the server binds 127.0.0.1 on a free port.
"""
import io
import json
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (str(_PKG), str(_PKG / "gov"), str(_REPO / "core")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import council  # noqa: E402

POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
BODY = {"call": "review", "reviewer_id": "r1", "packet": {"lines": []}}


class _Answer(BaseHTTPRequestHandler):
    status = 200
    payload = b"{}"
    content_type = "application/json"

    def do_POST(self):                           # noqa: N802 - http.server's name
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.send_response(self.status)
        self.send_header("Content-Type", self.content_type)
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *args):                # keep the test's output clean
        return


def _serve(status, payload, content_type="application/json"):
    handler = type("_Once", (_Answer,), {"status": status, "payload": payload,
                                         "content_type": content_type})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, "http://127.0.0.1:%d/v1/review" % (server.server_address[1],)


PACKET = {"artifact": {"sha256": "a" * 64}, "lines": [{"n": 1, "text": "x"}]}
SPEC = {"id": "r1"}


class Exchange(unittest.TestCase):
    def _reply(self, status, payload, content_type="application/json"):
        server, url = _serve(status, payload, content_type)
        try:
            return council._reply("review", 1, PACKET, SPEC, (1, 2), None,
                                  url=url, policy=POLICY)
        finally:
            server.shutdown()
            server.server_close()

    def test_an_error_answer_is_a_provider_failure_named(self):
        error = json.dumps({"error": "the provider refused this call"}).encode()
        kind, item = self._reply(500, error)
        self.assertEqual(kind, "failure")
        self.assertEqual(item.get("code"), council.COUNCIL_PROVIDER_FAILED, item)
        self.assertIn("500", item.get("detail") or "", item)

    def test_an_encoding_shape_is_a_malformed_reply_named(self):
        text = json.dumps({"reviewer_id": "r1", "verdict": "PASS"})
        kind, item = self._reply(200, text.encode("utf-16"),
                                 "application/json; charset=utf-16")
        self.assertEqual(kind, "failure")
        self.assertEqual(item.get("code"), council.COUNCIL_REPLY_MALFORMED, item)
        self.assertIn("not JSON", item.get("detail") or "", item)

    def test_the_transport_returns_the_error_body_whole(self):
        error = json.dumps({"error": "the provider refused this call"}).encode()
        server, url = _serve(500, error)
        try:
            status, raw = council.http_post_json(
                url, {"Content-Type": "application/json"}, BODY, timeout_s=20,
                policy=POLICY)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(status, 500)
        self.assertEqual(raw, error, "the body the provider sent, unchanged")


if __name__ == "__main__":
    unittest.main()
