#!/usr/bin/env python3
"""A fake Kimi Code host: a real loopback HTTP server for the adapter's tests.

It serves the calls of `host_api_table.json` — the table made from the host's
own API description — and it checks every request against that table before it
answers: the route, the method, the body's required keys and the query's keys.
A request outside the table gets the host's own refusal shape (`code` 40001,
`msg` "unsupported action"), and every answer is the host's envelope
`{code, msg, data, request_id}` with `code == 0`.

The shipped `HTTPTransport` talks to it in the adapter's tests, so a test
exercises the same code a governor runs, over a socket, with a real bearer
check.

The knobs are what a test needs from a host, one attribute each:

| knob | what it does |
|---|---|
| `lose_create_reply` | the create lands and the connection is dropped with no answer |
| `delay_listings` | the create lands only after that many listing calls |
| `outage` | every request is dropped with no answer, and nothing is applied |
| `swallow` | `{sid: n}`: the next n prompts on that session are dropped with no answer |
| `slow` | `(seconds, chunk)`: a listing answers very slowly, to test the deadline |
| `error` | `(code, msg)`: the next answer carries that refusal code |
| `drop_queue_on_cancel` | when True a cancel also empties the queue; by default the host starts the next queued prompt as a new turn (S3's finding) |

`requests` records one row per request that reached the server: the method, the
route name, the body's keys, and the bearer's hash — never the bearer.
"""
import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import host_api_table

TABLE = host_api_table.load()
CALLS = TABLE["calls"]
OK = TABLE["api"]["ok_code"]
ENVELOPE_KEYS = tuple(TABLE["api"]["envelope"])


def _pattern(path):
    parts = re.split(r"(\{[a-z_]+\})", path)
    out = []
    for part in parts:
        if part.startswith("{") and part.endswith("}"):
            out.append("(?P<%s>[^/]+?)" % part[1:-1])
        else:
            out.append(re.escape(part))
    return re.compile("^" + "".join(out) + "$")


ROUTES = [(name, row["method"], _pattern(row["path"]), row)
          for name, row in CALLS.items()]


def _sha(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:12]


class FakeHost:
    """One host process: sessions, queues, turns, and a server on its own port."""

    def __init__(self, server_id="srv-a", host_version="2.10.2",
                 token="testbearer-yyyyyyyyyyyyyyyy"):
        self.server_id = server_id
        self.host_version = host_version
        self.token = token
        self.sessions = {}
        self.requests = []
        self.creates = 0
        self.lists = 0
        self.pending = []
        self.lose_create_reply = False
        self.delay_listings = 0
        self.outage = False
        self.swallow = {}
        self.slow = None
        self.error = None
        self.drop_queue_on_cancel = False
        self.error_on = None
        self._seq = 0
        self._lock = threading.Lock()
        self.server = None
        self.port = None

    # -- lifecycle --------------------------------------------------------
    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    def start(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                owner._serve(self, "GET")

            def do_POST(self):
                owner._serve(self, "POST")

            def do_PUT(self):
                owner._serve(self, "PUT")

            def do_DELETE(self):
                owner._serve(self, "DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.owner = self
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever,
                         kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    # -- test knobs -------------------------------------------------------
    def add(self, session_id, title, metadata=None, activity="idle"):
        self.sessions[session_id] = {
            "id": session_id, "title": title, "activity": activity,
            "metadata": dict(metadata or {}), "turns": [], "queued": [],
            "active": None}
        return session_id

    def delete(self, session_id):
        self.sessions.pop(session_id, None)

    def finish(self, session_id, outcome="completed"):
        one = self.sessions.get(session_id)
        if not one or not one["active"]:
            return None
        turn = one["active"]
        one["active"] = None
        turn["status"] = "ended"
        turn["outcome"] = outcome
        one["turns"].append(turn)
        one["activity"] = "idle"
        self._advance(one)
        return turn

    def prompts_seen(self, prompt_id):
        for one in self.sessions.values():
            if one["active"] and one["active"]["prompt_id"] == prompt_id:
                return True
            if any(item["prompt_id"] == prompt_id for item in one["queued"]):
                return True
            for turn in one["turns"]:
                if turn["prompt_id"] == prompt_id or prompt_id in \
                        turn.get("prompt_ids", ()):
                    return True
        return False

    def turns_for(self, prompt_id):
        return [turn for one in self.sessions.values() for turn in one["turns"]
                if turn["prompt_id"] == prompt_id]

    def written(self):
        """Every text this host would have written: for the bearer's scan."""
        return "\n".join([repr(sorted(self.sessions.items())),
                          repr([(one["method"], one["route"], one["bearer"])
                                for one in self.requests])])

    # -- the server -------------------------------------------------------
    def _serve(self, handler, method):
        parsed = urlsplit(handler.path)
        target = parsed.path
        query = {key: values[0] for key, values in
                 parse_qs(parsed.query).items()}
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        body = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError):
                body = "not-json"
        bearer = handler.headers.get("Authorization") or ""
        name, match, row = self._route(method, target)
        with self._lock:
            self.requests.append({"method": method, "path": target,
                                  "route": name, "query": sorted(query),
                                  "keys": sorted(body) if isinstance(body, dict)
                                  and not isinstance(body, list) else [],
                                  "bearer": _sha(bearer)})
        if self.outage:
            self._drop(handler)
            return
        if bearer != "Bearer " + self.token:
            self._answer(handler, 401, 40101, "Unauthorized")
            return
        if name is None:
            self._answer(handler, 200, 40001,
                         f"unsupported action: {target.rsplit('/', 1)[-1]}")
            return
        if not isinstance(body, dict) and body is not None:
            self._answer(handler, 200, 40001, "the body is not an object")
            return
        body = body or {}
        for key in row["body_required"]:
            if key not in body:
                self._answer(handler, 200, 40001, f"no {key}")
                return
        unknown = sorted(set(body) - set(row["body_keys"]))
        if unknown:
            self._answer(handler, 200, 40001, f"unsupported field: {unknown}")
            return
        unknown_query = sorted(set(query) - set(row["query"]))
        if unknown_query:
            self._answer(handler, 200, 40001,
                         f"unsupported query: {unknown_query}")
            return
        if self.error is not None and self.error_on in (None, name):
            code, msg = self.error
            self.error = None
            self._answer(handler, 200, code, msg)
            return
        if self.slow is not None and name == "list":
            seconds, chunk = self.slow
            self.slow = None
            self._drip(handler, seconds, chunk)
            return
        status, code, msg, data = self._handle(name, match, body, query)
        self._answer(handler, status, code, msg, data)

    def _route(self, method, target):
        for name, want, pattern, row in ROUTES:
            if want != method:
                continue
            match = pattern.match(target)
            if match:
                return name, match.groupdict(), row
        return None, {}, None

    def _answer(self, handler, status, code, msg="", data=None):
        payload = json.dumps({"code": code, "msg": msg,
                              "data": data if data is not None else {},
                              "request_id": "req-%d" % len(self.requests)},
                             ensure_ascii=False).encode("utf-8")
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            handler.wfile.flush()
        except OSError:
            pass

    def _drop(self, handler):
        try:
            handler.close_connection = True
            handler.wfile.flush()
        except OSError:
            pass

    def _drip(self, handler, seconds, chunk):
        """A body that arrives a chunk at a time: the deadline has to end it."""
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        try:
            for _ in range(int(seconds)):
                handler.wfile.write(b" " * int(chunk))
                handler.wfile.flush()
                threading.Event().wait(1.0)
        except OSError:
            pass

    # -- the answers ------------------------------------------------------
    def _handle(self, name, path, body, query):
        if name == "meta":
            return 200, OK, "success", {
                "server_id": self.server_id, "server_version": self.host_version,
                "kimi_agent_protocol_version": "1.0.0", "product": "kimi-code-desktop",
                "started_at": 0, "home_dir": "<home>", "open_in_apps": [],
                "dangerous_bypass_auth": False,
                "capabilities": {"websocket": True, "file_upload": True,
                                 "fs_query": True, "mcp": True, "tasks": True,
                                 "interactions_list": True, "session_wait": True,
                                 "agent_close": True, "session_continue": True,
                                 "feedback": True}}
        if name == "list":
            self.lists += 1
            self._land()
            wanted = query.get("has_prompt")
            rows = [self._view(one) for one in sorted(self.sessions.values(),
                                                      key=lambda one: one["id"])
                    if wanted is None
                    or (wanted == "true") == bool(one["turns"] or one["active"])]
            return 200, OK, "success", {"items": rows, "total": len(rows),
                                        "has_more": False}
        if name == "create":
            self.creates += 1
            self._seq += 1
            sid = "session_%03d" % self._seq
            one = {"id": sid, "title": body.get("title") or "",
                   "activity": "idle", "metadata": dict(body.get("metadata") or {}),
                   "turns": [], "queued": [], "active": None,
                   "agent_config": dict(body.get("agent_config") or {})}
            if self.delay_listings:
                self.pending.append([self.delay_listings, sid, one])
            else:
                self.sessions[sid] = one
            if self.lose_create_reply:
                raise _Drop()
            return 200, OK, "success", self._view(one)
        sid = path.get("session_id")
        one = self.sessions.get(sid)
        if one is None:
            return 200, 40401, "session not found: %s" % sid, {}
        if name == "session":
            return 200, OK, "success", self._view(one)
        if name == "rename":
            if "title" in body:
                one["title"] = body["title"]
            if "metadata" in body:
                one["metadata"] = dict(body["metadata"] or {})
            return 200, OK, "success", {"session": self._view(one),
                                        "agent": {"id": "main"}}
        if name == "prompts":
            return 200, OK, "success", {
                "active": self._prompt_view(one["active"]) if one["active"] else None,
                "queued": [self._prompt_view(p) for p in one["queued"]]}
        if name == "turns":
            return 200, OK, "success", {"turns": list(one["turns"]),
                                        "has_more": False}
        if name == "prompt":
            prompt_id = path["prompt_id"]
            if self.swallow.get(sid, 0) > 0:
                self.swallow[sid] -= 1
                raise _Drop()
            return 200, OK, "success", self._prompt(one, prompt_id, body)
        if name == "abort":
            prompt_id = path["prompt_id"]
            for index, item in enumerate(one["queued"]):
                if item["prompt_id"] == prompt_id:
                    one["queued"].pop(index)
                    return 200, OK, "success", {"aborted": True}
            return 200, OK, "success", {"aborted": False}
        if name == "cancel":
            had = one["active"] is not None
            if had:
                self.finish(sid, "interrupted")
            if self.drop_queue_on_cancel:
                one["queued"] = []
            else:
                self._advance(one)
            return 200, OK, "success", {"cancelled": had}
        return 200, 40001, "unsupported action", {}

    @staticmethod
    def _view(one):
        return {"id": one["id"], "title": one["title"],
                "activity": one["activity"], "metadata": one["metadata"],
                "busy": one["activity"] != "idle",
                "last_turn_outcome": (one["turns"][-1]["outcome"]
                                      if one["turns"] else None),
                "agent_config": one.get("agent_config") or {},
                "created_at": 0}

    @staticmethod
    def _prompt_view(prompt):
        return {"prompt_id": prompt["prompt_id"],
                "status": prompt.get("status") or "queued",
                "content": prompt.get("content") or [],
                "user_message_id": "msg-" + prompt["prompt_id"],
                "created_at": 0}

    def _prompt(self, one, prompt_id, body):
        if self.prompts_seen(prompt_id):
            return {"prompt_id": prompt_id, "status": "running",
                    "accepted_as": "turn", "user_message_id": "msg-" + prompt_id,
                    "content": body.get("content")}
        delivery = body.get("delivery") or "queue"
        item = {"prompt_id": prompt_id, "content": body.get("content"),
                "status": "queued"}
        one["queued"].append(item)
        if one["active"] is None:
            self._advance(one)
            return {"prompt_id": prompt_id, "status": "running",
                    "accepted_as": "turn", "user_message_id": "msg-" + prompt_id,
                    "content": body.get("content")}
        if delivery == "steer":
            # S3's finding: the host makes a new turn, in parallel, and the
            # prompt id lands on that turn's user item.
            one["queued"].pop()
            self._seq += 1
            turn = {"turn_id": "turn_%03d" % self._seq, "ordinal": len(one["turns"]) + 2,
                    "prompt_id": prompt_id, "status": "running",
                    "outcome": None, "prompt_ids": [prompt_id],
                    "items": [{"type": "user_message", "status": "running",
                               "prompt_ids": [prompt_id], "text": "steer"}]}
            one["turns"].append(turn)
            return {"prompt_id": prompt_id, "status": "queued",
                    "accepted_as": "steer", "user_message_id": "msg-" + prompt_id,
                    "content": body.get("content")}
        return {"prompt_id": prompt_id, "status": "queued",
                "accepted_as": "queue", "user_message_id": "msg-" + prompt_id,
                "content": body.get("content")}

    def _advance(self, one):
        if one["active"] is not None or not one["queued"]:
            one["activity"] = "idle" if one["active"] is None else one["activity"]
            return
        item = one["queued"].pop(0)
        self._seq += 1
        item["status"] = "running"
        one["active"] = {"turn_id": "turn_%03d" % self._seq,
                         "ordinal": len(one["turns"]) + 1,
                         "prompt_id": item["prompt_id"],
                         "content": item.get("content") or [],
                         "prompt_ids": [item["prompt_id"]],
                         "status": "running", "outcome": None,
                         "items": [{"type": "user_message", "status": "running",
                                    "prompt_ids": [item["prompt_id"]],
                                    "text": "prompt"}]}
        one["activity"] = "turn"

    def _land(self):
        still = []
        for item in self.pending:
            item[0] -= 1
            if item[0] <= 0:
                self.sessions[item[1]] = item[2]
            else:
                still.append(item)
        self.pending = still


class _Drop(Exception):
    """The connection is dropped with no answer (a lost reply)."""


def _wrap(method):
    """Run a handler method; a `_Drop` closes the connection without answering."""
    def run(host, handler, verb):
        try:
            method(host, handler, verb)
        except _Drop:
            host._drop(handler)
    return run


FakeHost._serve = _wrap(FakeHost._serve)
