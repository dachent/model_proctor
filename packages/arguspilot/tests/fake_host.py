#!/usr/bin/env python3
"""A fake Kimi Code host: a real loopback HTTP server that tells the truth.

It serves the calls of `host_api_table.json` (the description's `$ref`s
resolved, Kimi Code Server API 2.11.0) and it checks itself **and** the caller
with one validator, `host_api_table.check`:

* every **request** is checked before it is answered: the route and method, the
  body against the body schema, and every query value against the query schema —
  with the types coerced the way a query string coerces (`true`/`false` to a
  boolean, digits to an integer). A query name the description does not have is
  **ignored** (the host facts, 2026-12-24); a value that does not fit is 40001.
* every **answer** it composes is checked against the call's success schema;
  extra and missing keys are refused, recorded in `invalid_answers` and answered
  503, so the fake cannot lie. Every test's `tearDown` asserts the list is empty.

The host facts of 2026-12-24 are behaviours here by name: the listing pages at
50 by default and at most 1000, `page=0` is 40001 and `page=1` is the first
page, page mode gives no `next_page_token`, token mode gives one while there is
more, `page_size` 0 or over the maximum is 40001, junk in `sort`/`busy`/
`has_prompt` is 40001, `archived=false` is the default and hides the archived
ones, `physical` `archived=true` is only the archived ones, and an unknown
prompt id answers 40402 for an abort.
"""
import hashlib
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import host_api_table

TABLE = host_api_table.load()
CALLS = TABLE["calls"]
OK = TABLE["api"]["ok_code"]
DEFAULT_PAGE = 50
MAX_PAGE = 1000
CONFLICT = 40927          # ErrorPromptIdConflict
NO_PROMPT = 40402         # an unknown prompt id
SORTS = ("created", "updated", "title", "recent")
#: The host's own default agent inside a session: the id the adapter reads a
#: session's turns by when nothing else is named (`session_host.DEFAULT_AGENT`),
#: and the one a session's own prompts are queued for.
DEFAULT_AGENT = "main"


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


def _coerce(schema, text):
    """A query string value read the way the schema types it; None if it cannot."""
    kind = (schema or {}).get("type")
    if kind == "boolean":
        if text in ("true", "false"):
            return text == "true"
        return None
    if kind == "integer":
        try:
            return int(text)
        except (TypeError, ValueError):
            return None
    return text


class _Drop(Exception):
    """The connection is dropped with no answer (a lost reply)."""


class FakeHost:
    """One host process: sessions, queues, turns, and a server on its own port."""

    def __init__(self, server_id="srv-a", host_version="2.11.0",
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
        self.page_size = DEFAULT_PAGE
        self.lose_before_act = False
        self.lose_after_act = False
        self.delay_listings = 0
        self.outage = False
        self.swallow = {}
        self.drip = None
        self.drip_headers = None
        self.error = None
        self.error_on = None
        self.lose_on = None
        self.drop_queue_on_cancel = False
        self.ignore_cancel = False     # a cancel the host answers but does not honour
        self.prompt_answer = None      # fields to add to (or change in) a reply
        self.prompt_not_landed = False # the reply says submitted false, nothing queued
        self.other_workspace = False   # a host that shows a different folder back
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
    def add(self, session_id, title, metadata=None, activity="idle",
            archived=False, background=False):
        """One session; `background` marks work that outlives the cancel.

        A session's background work is the host's own (`activity: background`,
        SES-1's third word): it ends with a cancel that includes it and goes on
        without one, so a fixture can tell the two requests apart by the host's
        answer rather than by the request's text.
        """
        self.sessions[session_id] = {
            "id": session_id, "title": title, "activity": activity,
            "metadata": dict(metadata or {}), "turns": [], "queued": [],
            "active": None, "turn": None, "archived": bool(archived),
            "background": bool(background), "others": {},
            "updated_at": self._now_ms()}
        return session_id

    def add_agent(self, session_id, agent_id, prompt_id=None, text="prompt"):
        """One more agent inside this session, with a turn of its own (SES-1).

        A session's own subagents are addressed as agents inside it, not as
        sessions, so a fixture that needs two agents' work in one session puts
        the second one here: `turns` answers for it by its id, and a cancel that
        names another agent leaves it running.
        """
        one = self.sessions[session_id]
        state = self._agent_state(one, agent_id)
        if prompt_id is not None and state.get("turn") is None:
            self._seq += 1
            state["turn"] = self._turn(state, prompt_id, text)
            state["active"] = {"prompt_id": prompt_id, "content": None,
                               "status": "running"}
        one["activity"] = self._activity_now(one)
        one["updated_at"] = self._now_ms()
        return state

    def delete(self, session_id):
        self.sessions.pop(session_id, None)

    @staticmethod
    def _now_ms():
        """The session's change time: the host's own progress counter.

        A real host moves it as a turn does work, which is what the governor's
        missed-progress fact reads; a double that never moved it would make
        every session look stalled.
        """
        return int(time.time() * 1000)

    def finish(self, session_id, outcome="completed", error=None,
               end_reason=None):
        one = self.sessions.get(session_id)
        if not one or not one.get("turn"):
            return None
        turn = self._end(one, one, outcome)
        if end_reason or error:
            turn["end_reason"] = end_reason or "error"
        if error:
            turn["error"] = dict(error)
        one["activity"] = "idle"
        self._advance(one)
        return turn

    @staticmethod
    def _others(one):
        """The session's agents other than the default one: id -> its own work."""
        return one.setdefault("others", {})

    def _agent_state(self, one, agent):
        """One agent's work inside this session: the default agent's, or its own."""
        if agent in (None, DEFAULT_AGENT):
            return one
        return self._others(one).setdefault(
            agent, {"turns": [], "queued": [], "active": None, "turn": None})

    def _states(self, one):
        """Every agent's work of this session: the default agent's first."""
        return [one] + list(self._others(one).values())

    def _activity_now(self, one):
        """The session's own word for what it is doing, from every agent's turn."""
        if any(state.get("turn") is not None for state in self._states(one)):
            return "turn"
        return "background" if one.get("background") else "idle"

    def _end(self, one, state, outcome="interrupted"):
        """One agent's running turn ends; the session's change time moves."""
        turn = state.get("turn")
        if turn is None:
            return None
        state["turn"] = None
        turn["status"] = "ended"
        turn["outcome"] = outcome
        state["turns"].append(turn)
        state["active"] = None
        one["updated_at"] = self._now_ms()
        return turn

    def land_prompt(self, session_id, prompt_id, text="prompt", delivery=None):
        """One prompt in the host's own state, with no connection to lose.

        A fixture that needs a running turn or a queued prompt puts it here, in
        the same handler the server runs: the wire is the product's to prove, and
        a fixture whose own send a starved server drops would otherwise assert on
        a state it never made. The answer is the route's own; a refusal raises.
        """
        body = {"content": [{"type": "text", "text": text}]}
        if delivery is not None:
            body["delivery"] = delivery
        status, code, msg, _data = self._handle(
            "prompt", {"session_id": session_id, "prompt_id": prompt_id},
            body, {})
        if status != 200 or code != OK:
            raise AssertionError("the prompt %r did not land: %s %s"
                                 % (prompt_id, code, msg))

    def prompts_seen(self, prompt_id):
        """Has any session taken this prompt id? (a fixture's own question)

        The host's own conflict is **per session** — the id lives in the
        session's path — so this reads every session only because a fixture
        that asks it wants "was it sent anywhere".
        """
        return any(self._prompt_id_taken(one, prompt_id)
                   for one in self.sessions.values())

    @staticmethod
    def _prompt_id_taken(one, prompt_id):
        """Is this id one this session already has, under any of its agents?"""
        for state in [one] + list((one.get("others") or {}).values()):
            if state.get("active") and state["active"]["prompt_id"] == prompt_id:
                return True
            if any(item["prompt_id"] == prompt_id
                   for item in state["queued"]):
                return True
            for turn in state["turns"] + ([state["turn"]]
                                          if state.get("turn") else []):
                for item in turn.get("items") or ():
                    if prompt_id in (item.get("prompt_ids") or ()):
                        return True
        return False

    def turns_for(self, prompt_id):
        return [turn for one in self.sessions.values()
                for state in [one] + list((one.get("others") or {}).values())
                for turn in state["turns"] + ([state["turn"]]
                                              if state.get("turn") else [])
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
                                  # the body as it came: a fixture that asks what
                                  # a call named (a cancel's agent) reads it here
                                  "body": dict(body) if isinstance(body, dict)
                                  else body,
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
        if (body is None and handler.command in ("POST", "PUT")
                and "application/json" in (handler.headers.get("Content-Type") or "")
                and not self.host_version.startswith("2.10")):
            # 2.11.0 refuses an empty body under a JSON content-type
            self._answer(handler, 200, 50001,
                         "Body cannot be empty when content-type is set to "
                         "'application/json'", None)
            return
        if body is None:
            body = {}
        if not isinstance(body, dict):
            self._answer(handler, 200, 40001, "the body is not an object", None)
            return
        problems = host_api_table.check(row["body"], body, f"{name}.body")
        if problems:
            self._answer(handler, 200, 40001, "; ".join(problems)[:200], None)
            return
        values = {}
        known = row["query"] or {}
        for key, text in query.items():
            if key not in known:            # the host ignores an unknown name
                continue
            value = _coerce(known[key], text)
            if value is None:
                self._answer(handler, 200, 40001,
                             f"{key} is not a {known[key].get('type')}", None)
                return
            problems = host_api_table.check(known[key], value, f"{name}.{key}")
            if problems:
                self._answer(handler, 200, 40001, "; ".join(problems)[:200],
                             None)
                return
            values[key] = value
        if self.error is not None and self.error_on in (None, name):
            code, msg = self.error
            self.error = None
            self._answer(handler, 200, code, msg, None)
            return
        if self.drip_headers is not None and name == "list":
            seconds = self.drip_headers
            self.drip_headers = None
            self._drip(handler, seconds, 16, None, headers_first=False)
            return
        if self.drip is not None and name == "list":
            seconds, chunk, length = self.drip
            self.drip = None
            self._drip(handler, seconds, chunk, length)
            return
        lose = self.lose_on
        if lose and lose[0] in (None, name):
            self.lose_on = None
            if lose[1] == "before":
                raise _Drop()
            self._handle(name, match, body, values)
            raise _Drop()
        if self.lose_before_act:
            self.lose_before_act = False
            raise _Drop()
        status, code, msg, data = self._handle(name, match, body, values)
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
            by_version = CALLS[name].get("answer_by_version") or {}
            schema = by_version.get(self.host_version,
                                    CALLS[name]["answer"]["ok"])
            try:
                problems = host_api_table.check(schema, envelope,
                                                f"{name}.answer")
            except host_api_table.UnknownWord as exc:
                problems = [str(exc)]
            if problems:
                self.invalid_answers.append({"call": name,
                                             "problems": problems[:6]})
                envelope = {"code": 50301,
                            "msg": "the fake's answer does not fit the table",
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

    def _drip(self, handler, seconds, chunk, length, headers_first=True):
        """A body (or the headers) that arrives a chunk at a time."""
        if not headers_first:
            try:
                for _ in range(int(seconds) * 5):
                    handler.wfile.write(b" ")
                    handler.wfile.flush()
                    threading.Event().wait(0.2)
            except OSError:
                pass
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        if length:
            handler.send_header("Content-Length",
                                str(int(seconds) * int(chunk)))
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
                "kimi_agent_protocol_version": "1.0.0",
                "product": "kimi-code-desktop", "started_at": self.started_at,
                "home_dir": "<home>", "open_in_apps": [],
                "dangerous_bypass_auth": False,
                "capabilities": {"prompt_submit_ack": True,
                                 "websocket": True, "file_upload": True,
                                 "fs_query": True, "mcp": True, "tasks": True,
                                 "interactions_list": True, "session_wait": True,
                                 "agent_close": True, "session_continue": True,
                                 "feedback": True}}
        if name == "list":
            self.lists += 1
            self._land()
            archived = query.get("archived", "false")
            archived = archived if isinstance(archived, str) else (
                "true" if archived else "false")
            wanted = query.get("has_prompt")
            rows = []
            for one in sorted(self.sessions.values(), key=lambda one: one["id"]):
                if archived == "true" and not one["archived"]:
                    continue
                if archived != "true" and one["archived"]:
                    continue
                if wanted is not None and wanted != "any":
                    has = bool(one["turns"] or one.get("turn"))
                    if bool(wanted) != has:
                        continue
                rows.append(self._view(one))
            given_size = query.get("page_size")
            size = self.page_size if given_size is None else int(given_size)
            if size < 1 or size > MAX_PAGE:
                return 200, 40001, "page_size out of range", None
            sort = query.get("sort")
            if sort is not None and sort not in SORTS:
                return 200, 40001, "sort is not one of the host's", None
            if "page" in query:
                page = int(query["page"])
                if page < 1:
                    return 200, 40001, "page is 1-based", None
                start = (page - 1) * size
                page_rows = rows[start:start + size]
                more = start + size < len(rows)
                token = None
            else:
                offset = 0
                given = query.get("page_token")
                if given:
                    try:
                        offset = int(str(given).split("-")[-1])
                    except ValueError:
                        offset = 0
                page_rows = rows[offset:offset + size]
                more = offset + size < len(rows)
                token = ("page-%d" % (offset + size)) if more else None
            data = {"items": page_rows, "total": len(rows),
                    "has_more": more}
            if token:
                data["next_page_token"] = token
            return 200, OK, "success", data
        if name == "create":
            self.creates += 1
            self._seq += 1
            sid = "session_%03d" % self._seq
            root = body.get("workspace_root")
            named = body.get("workspace_id")
            if isinstance(root, str) and root and not named:
                # the live app 2.11.0 (2026-12-26): POST /sessions with title and
                # workspace_root answers `wd_<folder name>_<12 hex>`, and the
                # cwd is the text sent, unchanged (forward slashes stay forward)
                base = root.replace("\\", "/").rstrip("/").split("/")[-1]
                low = base.lower()
                slug = "".join(ch if ch in "abcdefghijklmnopqrstuvwxyz0123456789._-"
                               else "-" for ch in low).strip("-") or "root"
                named = "wd_%s_%012x" % (slug, self._seq)
            one = {"id": sid, "title": body.get("title") or "",
                   "activity": "idle",
                   "metadata": dict(body.get("metadata") or {}),
                   "turns": [], "queued": [], "active": None, "turn": None,
                   "archived": False, "others": {},
                   "workspace_id": named,
                   "cwd": root or named}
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
                "active": self._prompt_view(one["active"]) if one["active"]
                else None,
                "queued": [self._prompt_view(p) for p in one["queued"]]}
        if name == "turns":
            state = self._agent_state(one, path.get("agent_id"))
            return 200, OK, "success", {"turns": list(state["turns"]),
                                        "has_more": False}
        if name == "prompt":
            prompt_id = path["prompt_id"]
            if self.swallow.get(sid, 0) > 0:
                self.swallow[sid] -= 1
                raise _Drop()
            if self._prompt_id_taken(one, prompt_id):
                return 200, CONFLICT, "prompt id already in use", None
            if self.prompt_not_landed:
                self.prompt_not_landed = False
                return 200, OK, "success", {
                    "prompt_id": prompt_id,
                    "user_message_id": "msg-" + prompt_id,
                    "content": body.get("content"),
                    "created_at": self.started_at, "submitted": False}
            answer = self._prompt(one, prompt_id, body)
            if self.prompt_answer is not None:
                merged = dict(answer)
                for key, value in self.prompt_answer.items():
                    if value is None:
                        merged.pop(key, None)
                    else:
                        merged[key] = value
                if self.prompt_answer.get("submitted", "keep") == "keep"                         and not self.host_version.startswith("2.10")                         and "submitted" not in merged:
                    merged["submitted"] = True
                return 200, OK, "success", merged
            return 200, OK, "success", answer
        if name == "abort":
            prompt_id = path["prompt_id"]
            for index, item in enumerate(one["queued"]):
                if item["prompt_id"] == prompt_id:
                    one["queued"].pop(index)
                    return 200, OK, "success", {"aborted": True}
            if one["active"] and one["active"]["prompt_id"] == prompt_id:
                # 2.11.0: aborting the running prompt stops that turn
                self.finish(sid, "interrupted")
                return 200, OK, "success", {"aborted": True}
            return 200, NO_PROMPT, "prompt not found: %s" % prompt_id, None
        if name == "cancel":
            if self.ignore_cancel:
                return 200, OK, "success", {"cancelled": False}
            # SES-1: the cancel names an agent when the caller means one agent's
            # work; a cancel that names none ends the whole session's work, every
            # agent's. `include_background` is the session's own work either way.
            agent = body.get("agent_id")
            states = [self._agent_state(one, agent)] if agent else self._states(one)
            if one.get("background") and body.get("include_background") is True:
                one["background"] = False
            had = any(state.get("turn") is not None for state in states)
            for state in states:
                self._end(one, state, "interrupted")
            if self.drop_queue_on_cancel:
                for state in states:
                    state["queued"] = []
            else:
                for state in states:
                    self._advance(one, state)
            one["activity"] = self._activity_now(one)
            return 200, OK, "success", {"cancelled": had}
        return 200, 40001, "unsupported action", None

    def _agent(self):
        return {"status": "idle", "compacting": False, "plan_mode": False,
                "swarm_mode": False, "tower_mode": False}

    def _view(self, one):
        view = {"id": one["id"], "title": one["title"],
                "activity": one["activity"], "metadata": one["metadata"],
                "archived": bool(one.get("archived")),
                "created_at": self.started_at,
                "updated_at": one.get("updated_at", self.updated_at)}
        named = one.get("workspace_id")
        if named and not self.other_workspace:
            # the create named a workspace (and, for a lane, its folder): the
            # view shows both back
            view["workspace_id"] = named
            view["cwd"] = one.get("cwd") or named
        elif named:
            # a host that answers with another folder: the start must refuse it
            view["workspace_id"] = "wd_elsewhere_%012x" % 0
            view["cwd"] = "<another folder>"
        else:
            view["workspace_id"] = "wd_test_0123456789ab"
            view["cwd"] = "<cwd>"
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
        one["updated_at"] = self._now_ms()
        if one.get("turn") is None:
            self._advance(one)
            answer = {"prompt_id": prompt_id,
                      "user_message_id": "msg-" + prompt_id,
                      "content": body.get("content"),
                      "created_at": self.started_at}
            if self.host_version.startswith("2.10"):
                answer["status"] = "running"
                answer["accepted_as"] = "turn"
            else:
                answer["submitted"] = True
                answer["status"] = "queued"
            return answer
        if delivery == "steer":
            one["queued"].pop()
            self._seq += 1
            one["turns"].append(self._turn(one, prompt_id, "steer",
                                           running=False))
            return self._prompt_taken(prompt_id, body, "steer")
        return self._prompt_taken(prompt_id, body, "queue")

    def _prompt_taken(self, prompt_id, body, accepted):
        answer = {"prompt_id": prompt_id,
                  "user_message_id": "msg-" + prompt_id,
                  "content": body.get("content"),
                  "created_at": self.started_at}
        if self.host_version.startswith("2.10"):
            answer["status"] = "queued"
            answer["accepted_as"] = accepted
        else:
            answer["submitted"] = True
            answer["status"] = "queued"
            answer["accepted_as"] = accepted
        return answer

    def _turn(self, state, prompt_id, text, running=True):
        """One turn as the description holds it (ordinal, kind, steps, items)."""
        return {"turn_id": "turn_%03d" % self._seq,
                "ordinal": len(state["turns"]) + 1, "kind": "agent",
                "status": "running" if running else "ended",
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

    def _advance(self, one, state=None):
        state = one if state is None else state
        if state.get("turn") is not None or not state["queued"]:
            return
        item = state["queued"].pop(0)
        self._seq += 1
        item["status"] = "running"
        state["active"] = item
        # WIRE-A: the turn carries the prompt's own text, as the real host's
        # turn carries the message it was given (it was the literal "prompt")
        text = " ".join(part.get("text") or "" for part in
                        (item.get("content") or () ) if isinstance(part, dict)).strip()
        state["turn"] = self._turn(state, item["prompt_id"], text or "prompt")
        one["activity"] = "turn"
        one["updated_at"] = self._now_ms()

    def _land(self):
        still = []
        for item in self.pending:
            item[0] -= 1
            if item[0] <= 0:
                self.sessions[item[1]] = item[2]
            else:
                still.append(item)
        self.pending = still
