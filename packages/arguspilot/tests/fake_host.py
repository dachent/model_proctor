#!/usr/bin/env python3
"""A fake Kimi Code host: a real loopback HTTP server that tells the truth.

It serves the calls of `host_api_table.json` — the table made from the host's
own description, `$ref`s resolved — and it **checks itself against that table**:

* every request is checked before it is answered (route, method, body against
  the body schema, query keys against the query set);
* every answer it composes is checked against the call's success schema, with
  extra and missing keys refused. An answer that does not fit is not sent:
  it is recorded in `invalid_answers` and answered 503, so a test can assert the
  fake never lied (`Base` does, in `tearDown`).

The host's own behaviours S3 measured are here by name: the listing pages at
`page_size` with `has_more`/`next_page_token`; a used prompt id answers 40927;
an idle session answers `cancelled:false`; a prompt that has started answers
`aborted:false`; a restart publishes a new `server_id`; a reply can be lost
**before** the act or **after** it; and a body can be dripped.

The shipped `HTTPTransport` talks to it in the adapter's tests: the same code a
governor runs, over a socket, with a real bearer check.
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
PAGE = 100
CONFLICT = 40927          # the description's ErrorPromptIdConflict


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


def _type_ok(kind, value):
    if kind is None:
        return True
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "null":
        return value is None
    return True


def check(schema, value, where="", out=None):
    """Every way `value` does not fit `schema`; [] means it fits."""
    out = out if out is not None else []
    if not isinstance(schema, dict):
        return out
    for alt_key in ("anyOf", "oneOf"):
        if isinstance(schema.get(alt_key), list):
            best = None
            for alt in schema[alt_key]:
                found = check(alt, value, where, [])
                if not found:
                    return out
                best = found if best is None else best
            out.extend(best or [f"{where}: no alternative fits"])
            return out
    if schema.get("nullable") and value is None:
        return out
    enum = schema.get("enum")
    if enum is not None and value not in enum:
        out.append(f"{where}: {value!r} is not one of {enum}")
    kind = schema.get("type")
    if kind is not None and not _type_ok(kind, value):
        out.append(f"{where}: {type(value).__name__} is not {kind}")
        return out
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or ():
            if key not in value:
                out.append(f"{where}: no {key}")
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    out.append(f"{where}: extra {key}")
        for key, inner in props.items():
            if key in value:
                check(inner, value[key], f"{where}.{key}", out)
    if isinstance(value, list) and schema.get("items"):
        for index, one in enumerate(value):
            check(schema["items"], one, f"{where}[{index}]", out)
    return out


def _fits(schema, value):
    return check(schema, value, "answer")


class _Drop(Exception):
    """The connection is dropped with no answer (a lost reply)."""


class FakeHost:
    """One host process: sessions, queues, turns, and a server on its own port."""

    def __init__(self, server_id="srv-a", host_version="2.10.2",
                 token="testbearer-yyyyyyyyyyyyyyyy"):
        self.server_id = server_id
        self.host_version = host_version
        self.token = token
        self.sessions = {}
        self.requests = []
        self.invalid_answers = []
        self.creates = 0
        self.lists = 0
        self.pending = []
        self.page_size_cap = PAGE
        self.lose_before_act = False
        self.lose_after_act = False
        self.delay_listings = 0
        self.outage = False
        self.swallow = {}
        self.drip = None
        self.error = None
        self.error_on = None
        self.lose_on = None
        self.drop_queue_on_cancel = False
        self._seq = 0
        self._lock = threading.Lock()
        self.server = None
        self.port = None
        self.started_at = 1_798_000_000_000
        self.updated_at = 1_798_000_000_000

    # -- lifecycle --------------------------------------------------------
    def __enter__(self):
        return self.start()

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

    def restart(self, server_id=None):
        """A host restart: a new `server_id`, the same sessions."""
        self.server_id = server_id or ("srv-%d" % (len(self.requests) + 2))
        return self.server_id

    # -- test knobs -------------------------------------------------------
    def add(self, session_id, title, metadata=None, activity="idle"):
        self.sessions[session_id] = {
            "id": session_id, "title": title, "activity": activity,
            "metadata": dict(metadata or {}), "turns": [], "queued": [],
            "active": None, "turn": None, "archived": False}
        return session_id

    def delete(self, session_id):
        self.sessions.pop(session_id, None)

    def finish(self, session_id, outcome="completed"):
        one = self.sessions.get(session_id)
        if not one or not one.get("turn"):
            return None
        turn = one["turn"]
        one["turn"] = None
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
            for turn in one["turns"] + ([one["turn"]] if one.get("turn") else []):
                for item in turn.get("items") or ():
                    if prompt_id in (item.get("prompt_ids") or ()):
                        return True
        return False

    def turns_for(self, prompt_id):
        return [turn for one in self.sessions.values()
                for turn in one["turns"] + ([one["turn"]] if one.get("turn")
                                            else [])
                if any(prompt_id in (item.get("prompt_ids") or ())
                       for item in turn.get("items") or ())]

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
                                  else [],
                                  "bearer": _sha(bearer)})
        try:
            self._dispatch(handler, name, match, row, body, query, bearer)
        except _Drop:
            try:
                handler.close_connection = True
                handler.wfile.flush()
            except OSError:
                pass

    def _dispatch(self, handler, name, match, row, body, query, bearer):
        if self.outage:
            raise _Drop()
        if bearer != "Bearer " + self.token:
            self._answer(handler, 401, 40101, "Unauthorized", None)
            return
        if name is None:
            self._answer(handler, 200, 40001,
                         f"unsupported action: {handler.path.rsplit('/', 1)[-1]}",
                         None)
            return
        if body is None:
            body = {}
        if not isinstance(body, dict):
            self._answer(handler, 200, 40001, "the body is not an object", None)
            return
        problems = _fits(row["body"], body)
        if problems:
            self._answer(handler, 200, 40001, "; ".join(problems)[:200], None)
            return
        unknown_query = sorted(set(query) - set(row["query"]))
        if unknown_query:
            self._answer(handler, 200, 40001,
                         f"unsupported query: {unknown_query}", None)
            return
        if self.error is not None and self.error_on in (None, name):
            code, msg = self.error
            self.error = None
            self._answer(handler, 200, code, msg, None)
            return
        if self.drip is not None and name == "list":
            seconds, chunk = self.drip
            self.drip = None
            self._drip(handler, seconds, chunk)
            return
        lose = self.lose_on
        if lose and lose[0] in (None, name):
            when = lose[1]
            self.lose_on = None
            if when == "before":
                raise _Drop()
            status, code, msg, data = self._handle(name, match, body, query)
            raise _Drop()
        if self.lose_before_act:
            self.lose_before_act = False
            raise _Drop()
        status, code, msg, data = self._handle(name, match, body, query)
        if self.lose_after_act:
            self.lose_after_act = False
            raise _Drop()
        self._answer(handler, status, code, msg, data, name)

    def _route(self, method, target):
        for name, want, pattern, row in ROUTES:
            if want != method:
                continue
            match = pattern.match(target)
            if match:
                return name, match.groupdict(), row
        return None, {}, None

    def _answer(self, handler, status, code, msg="", data=None, name=None):
        envelope = {"code": code, "msg": msg,
                    "data": data if code != OK else data,
                    "request_id": "req-%d" % len(self.requests)}
        if code == OK and name is not None:
            problems = _fits(CALLS[name]["answer"]["ok"], envelope)
            if problems:
                self.invalid_answers.append({"call": name,
                                             "problems": problems[:6]})
                envelope = {"code": 50301, "msg": "the fake's answer does not "
                                                  "fit the table",
                            "data": None, "request_id": envelope["request_id"]}
                status, code = 503, 50301
        payload = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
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
                threading.Event().wait(0.2)
        except OSError:
            pass

    # -- the answers ------------------------------------------------------
    def _handle(self, name, path, body, query):
        if name == "meta":
            return 200, OK, "success", {
                "server_id": self.server_id, "server_version": self.host_version,
                "kimi_agent_protocol_version": "1.0.0", "product": "kimi-code-desktop",
                "started_at": self.started_at, "home_dir": "<home>",
                "open_in_apps": [], "dangerous_bypass_auth": False,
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
            start = int(query.get("page") or 0)
            size = min(int(query.get("page_size") or self.page_size_cap),
                       self.page_size_cap)
            page = rows[start * size:(start + 1) * size]
            has_more = (start + 1) * size < len(rows)
            return 200, OK, "success", {
                "items": page, "total": len(rows), "has_more": has_more,
                "next_page_token": ("page-%d" % (start + 1)) if has_more else ""}
        if name == "create":
            self.creates += 1
            self._seq += 1
            sid = "session_%03d" % self._seq
            one = {"id": sid, "title": body.get("title") or "",
                   "activity": "idle", "metadata": dict(body.get("metadata") or {}),
                   "turns": [], "queued": [], "active": None, "archived": False}
            if self.delay_listings:
                self.pending.append([self.delay_listings, sid, one])
            else:
                self.sessions[sid] = one
            return 200, OK, "success", self._view(one)
        sid = path.get("session_id")
        one = self.sessions.get(sid)
        if one is None:
            return 200, 40401, "session not found: %s" % sid, None
        if name == "session":
            return 200, OK, "success", self._view(one)
        if name == "rename":
            if "title" in body:
                one["title"] = body["title"]
            if "metadata" in body:
                one["metadata"] = dict(body["metadata"] or {})
            return 200, OK, "success", {"session": self._view(one),
                                        "agent": self._agent()}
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
            if self.prompts_seen(prompt_id):
                return 200, CONFLICT, "prompt id already in use", None
            return 200, OK, "success", self._prompt(one, prompt_id, body)
        if name == "abort":
            prompt_id = path["prompt_id"]
            for index, item in enumerate(one["queued"]):
                if item["prompt_id"] == prompt_id:
                    one["queued"].pop(index)
                    return 200, OK, "success", {"aborted": True}
            return 200, OK, "success", {"aborted": False}
        if name == "cancel":
            had = one.get("turn") is not None
            if had:
                self.finish(sid, "interrupted")
            if self.drop_queue_on_cancel:
                one["queued"] = []
            else:
                self._advance(one)
            return 200, OK, "success", {"cancelled": had}
        return 200, 40001, "unsupported action", None

    def _agent(self):
        """The agent block the description requires beside a session."""
        return {"status": "idle", "compacting": False, "plan_mode": False,
                "swarm_mode": False, "tower_mode": False}

    def _view(self, one):
        view = {"id": one["id"], "title": one["title"],
                "activity": one["activity"], "metadata": one["metadata"],
                "archived": bool(one.get("archived")),
                "workspace_id": "ws-test", "cwd": "<cwd>",
                "created_at": self.started_at, "updated_at": self.updated_at}
        if one["turns"]:
            view["last_turn_outcome"] = one["turns"][-1]["outcome"]
        return view

    def _prompt_view(self, prompt):
        return {"prompt_id": prompt["prompt_id"],
                "status": prompt.get("status") or "queued",
                "content": prompt.get("content") or [],
                "user_message_id": "msg-" + prompt["prompt_id"],
                "created_at": self.started_at}

    def _prompt(self, one, prompt_id, body):
        delivery = body.get("delivery") or "queue"
        item = {"prompt_id": prompt_id, "content": body.get("content"),
                "status": "queued"}
        one["queued"].append(item)
        if one["active"] is None:
            self._advance(one)
            return {"prompt_id": prompt_id, "status": "running",
                    "accepted_as": "turn", "user_message_id": "msg-" + prompt_id,
                    "content": body.get("content"),
                    "created_at": self.started_at}
        if delivery == "steer":
            one["queued"].pop()
            self._seq += 1
            turn = self._turn(one, prompt_id, "steer", running=False)
            one["turns"].append(turn)
            return {"prompt_id": prompt_id, "status": "queued",
                    "accepted_as": "steer", "user_message_id": "msg-" + prompt_id,
                    "content": body.get("content"),
                    "created_at": self.started_at}
        return {"prompt_id": prompt_id, "status": "queued",
                "accepted_as": "queue", "user_message_id": "msg-" + prompt_id,
                "content": body.get("content"),
                "created_at": self.started_at}

    def _turn(self, one, prompt_id, text, running=True):
        """One turn as the description holds it (ordinal, kind, steps, items)."""
        ordinal = len(one["turns"]) + 1
        return {"turn_id": "turn_%03d" % self._seq, "ordinal": ordinal,
                "kind": "agent", "status": "running" if running else "ended",
                "started_at": self.started_at,
                "steps": [{"index": 1, "outcome": "completed",
                           "finish_reason": "stop",
                           "started_at": self.started_at}],
                "items": [{"type": "user_message", "status": "running",
                           "prompt_ids": [prompt_id], "text": text,
                           "origin": {"kind": "user"}, "placement": "opener",
                           "attachments": [], "skills": [],
                           "item_id": "item-%03d" % self._seq,
                           "created_at": self.started_at}]}

    def _advance(self, one):
        if one.get("turn") is not None or not one["queued"]:
            return
        item = one["queued"].pop(0)
        self._seq += 1
        item["status"] = "running"
        one["active"] = item
        one["turn"] = self._turn(one, item["prompt_id"], "prompt")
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
