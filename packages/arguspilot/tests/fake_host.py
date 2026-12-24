#!/usr/bin/env python3
"""A fake Kimi Code host for the session adapter's tests (SES-1).

It speaks the endpoint table of `session_host.ENDPOINTS`, carries its **own**
copy of that table (`SHAPES`) written from S3's record, and the contract test
compares the two: a changed shape on either side fails it.

The fake is in-process, holds no port and starts no process. What a test needs
from a host is a knob, and each knob is one attribute:

| knob | what it does |
|---|---|
| `lose_create_reply` | the create lands and no answer comes back (`Answer(0)`) |
| `delay_listings` | the create lands only after that many list calls |
| `outage` | every request comes back as no answer, and nothing is applied |
| `swallow` | `{sid: n}`: the next n prompts on that session vanish without a queue entry |
| `unreadable_activity` | sessions whose activity answers `unreadable` |
| `delete(sid)` | a host-side deletion of a session |

`requests` records one row per request that reached the host: the method, the
path, the body's keys and the bearer's hash — never the bearer.
"""
import hashlib
import re

import session_host

SHAPES = {
    "status": ("GET", "/status", (), ("instance_id", "version")),
    "list": ("GET", "/sessions", (), ("sessions",)),
    "create": ("POST", "/sessions", ("title", "metadata"),
               ("session_id", "title")),
    "read": ("GET", "/sessions/{sid}", (), ("session_id", "title", "state")),
    "rename": ("POST", "/sessions/{sid}/profile", ("title",),
               ("session_id", "title")),
    "prompt": ("POST", "/sessions/{sid}/prompts", ("prompt_id", "text"),
               ("prompt_id", "accepted")),
    "steer": ("POST", "/sessions/{sid}/steers", ("prompt_id", "text"),
              ("prompt_id", "accepted")),
    "abort": ("DELETE", "/sessions/{sid}/prompts/{prompt_id}", (),
              ("prompt_id", "aborted")),
    "cancel": ("POST", "/sessions/{sid}/cancel", (),
               ("session_id", "cancelled")),
    "activity": ("GET", "/sessions/{sid}/activity", (),
                 ("activity", "turn", "queued")),
    "turns": ("GET", "/sessions/{sid}/turns", (), ("turns",)),
}


def _pattern(template):
    parts = re.split(r"(\{[a-z_]+\})", template)
    out = []
    for part in parts:
        if part.startswith("{") and part.endswith("}"):
            out.append("(?P<%s>[^/]+)" % part[1:-1])
        else:
            out.append(re.escape(part))
    return re.compile("^" + "".join(out) + "$")


def _sha(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:12]


class FakeHost:
    """One host process, as its sessions and turns would be."""

    def __init__(self, instance):
        self.instance = instance
        self.sessions = {}          # sid -> {"title", "metadata", "state"}
        self.queued = {}            # sid -> [{"prompt_id", "text"}]
        self.running = {}           # sid -> {"turn_id", "prompt_id", ...}
        self.turns = {}             # sid -> [{"turn_id", "prompt_id", "state"}]
        self.requests = []
        self.creates = 0
        self.lists = 0
        self.pending = []           # (listings_left, row)
        self.lose_create_reply = False
        self.delay_listings = 0
        self.outage = False
        self.swallow = {}
        self.unreadable_activity = set()
        self._seq = 0

    # -- test knobs -------------------------------------------------------
    def add(self, session_id, title, metadata=None):
        """A session that already exists (the bootstrap file's, say)."""
        self.sessions[session_id] = {"title": title,
                                     "metadata": dict(metadata or {}),
                                     "state": "active"}
        self.queued[session_id] = []
        self.turns[session_id] = []
        self.running[session_id] = None
        return session_id

    def delete(self, session_id):
        for shelf in (self.sessions, self.queued, self.turns, self.running):
            shelf.pop(session_id, None)

    def finish(self, session_id, state="completed"):
        """End the running turn the way a host ends it."""
        turn = self.running.get(session_id)
        if turn is None:
            return None
        self.running[session_id] = None
        self.turns[session_id].append({"turn_id": turn["turn_id"],
                                       "prompt_id": turn["prompt_id"],
                                       "state": state,
                                       "steers": turn["steers"]})
        return turn

    def prompts_seen(self, prompt_id):
        for shelf in self.queued.values():
            for one in shelf:
                if one["prompt_id"] == prompt_id:
                    return True
        for turn in self.running.values():
            if turn and turn["prompt_id"] == prompt_id:
                return True
        for shelf in self.turns.values():
            if any(one["prompt_id"] == prompt_id for one in shelf):
                return True
        return False

    def turns_for(self, prompt_id):
        return [one for shelf in self.turns.values() for one in shelf
                if one["prompt_id"] == prompt_id]

    def written(self):
        """Every text this host would have written: for the bearer's scan."""
        return "\n".join([repr(sorted(self.sessions.items())),
                          repr(sorted(self.turns.items())),
                          repr([(one["method"], one["path"], one["bearer"])
                                for one in self.requests])])

    # -- the transport ----------------------------------------------------
    def __call__(self, instance, method, path, body, headers):
        name, match = self._route(method, path)
        self.requests.append({"method": method, "path": path, "call": name,
                              "keys": sorted(body or {}),
                              "bearer": _sha(headers.get("Authorization"))})
        if self.outage:
            return session_host._Answer(0)
        if instance.instance_id != self.instance.instance_id:
            return session_host._Answer(404, {"error": "no_instance"})
        if headers.get("Authorization") != "Bearer " + self.instance.token:
            return session_host._Answer(401, {"error": "bearer"})
        if name is None:
            return session_host._Answer(404, {"error": "no_endpoint"})
        for key in SHAPES[name][2]:
            if not body or key not in body:
                return session_host._Answer(400, {"error": "shape_missing"})
        return self._answer(name, match, body or {})

    def _route(self, method, path):
        for name, (want_method, template, _keys, _answer) in SHAPES.items():
            if want_method != method:
                continue
            match = _pattern(template).match(path)
            if match:
                return name, match.groupdict()
        return None, {}

    # -- the answers ------------------------------------------------------
    def _answer(self, name, path, body):
        if name == "status":
            return session_host._Answer(200, {
                "instance_id": self.instance.instance_id,
                "version": self.instance.version})
        if name == "list":
            self.lists += 1
            self._land()
            return session_host._Answer(200, {"sessions": [
                {"session_id": sid, "title": row["title"],
                 "metadata": row["metadata"], "state": row["state"]}
                for sid, row in sorted(self.sessions.items())]})
        if name == "create":
            self.creates += 1
            self._seq += 1
            sid = "hs-%03d" % self._seq
            row = {"title": body["title"],
                   "metadata": dict(body["metadata"]), "state": "active"}
            self.queued[sid] = []
            self.turns[sid] = []
            self.running[sid] = None
            if self.delay_listings:
                self.pending.append([self.delay_listings, sid, row])
            else:
                self.sessions[sid] = row
            if self.lose_create_reply:
                return session_host._Answer(0)
            return session_host._Answer(201, {"session_id": sid,
                                              "title": row["title"]})
        sid = path.get("sid")
        if sid is not None and sid not in self.sessions:
            return session_host._Answer(404, {"error": "no_session"})
        if name == "read":
            row = self.sessions[sid]
            return session_host._Answer(200, {
                "session_id": sid, "title": row["title"],
                "state": row["state"], "metadata": row["metadata"]})
        if name == "rename":
            self.sessions[sid]["title"] = body["title"]
            return session_host._Answer(200, {"session_id": sid,
                                              "title": body["title"]})
        if name == "prompt":
            if self.swallow.get(sid, 0) > 0:
                self.swallow[sid] -= 1
                return session_host._Answer(0)      # a restart ate it: no reply
            self._prompt(sid, body["prompt_id"], body["text"])
            return session_host._Answer(202, {"prompt_id": body["prompt_id"],
                                              "accepted": True})
        if name == "steer":
            turn = self.running.get(sid)
            if turn is None:
                return session_host._Answer(409, {"error": "no_running_turn"})
            turn["steers"].append({"prompt_id": body["prompt_id"],
                                   "text": body["text"]})
            return session_host._Answer(202, {"prompt_id": body["prompt_id"],
                                              "accepted": True})
        if name == "abort":
            wanted = path["prompt_id"]
            shelf = self.queued.get(sid, [])
            for index, one in enumerate(shelf):
                if one["prompt_id"] == wanted:
                    shelf.pop(index)
                    return session_host._Answer(200, {"prompt_id": wanted,
                                                      "aborted": True})
            turn = self.running.get(sid)
            if turn and turn["prompt_id"] == wanted:
                return session_host._Answer(409, {"error": "running_not_queued"})
            return session_host._Answer(404, {"error": "no_prompt"})
        if name == "cancel":
            ended = self.finish(sid, "cancelled")
            return session_host._Answer(200, {"session_id": sid,
                                              "cancelled": ended is not None})
        if name == "activity":
            if sid in self.unreadable_activity:
                return session_host._Answer(200, {"activity": "unreadable",
                                                  "turn": None, "queued": []})
            turn = self.running.get(sid)
            return session_host._Answer(200, {
                "activity": "busy" if turn else "idle",
                "turn": dict(turn) if turn else None,
                "queued": [one["prompt_id"] for one in self.queued.get(sid, [])]})
        if name == "turns":
            return session_host._Answer(200, {"turns": list(self.turns.get(sid, []))})
        return session_host._Answer(404, {"error": "no_endpoint"})

    def _prompt(self, sid, prompt_id, text):
        if self.prompts_seen(prompt_id):
            return                       # one id, one run
        self.queued[sid].append({"prompt_id": prompt_id, "text": text})
        if self.running.get(sid) is None:
            self._start(sid)

    def _start(self, sid):
        shelf = self.queued.get(sid) or []
        if not shelf:
            return
        one = shelf.pop(0)
        self._seq += 1
        self.running[sid] = {"turn_id": "turn-%03d" % self._seq,
                             "prompt_id": one["prompt_id"],
                             "text": one["text"], "steers": []}

    def _land(self):
        """Apply the creates whose delay has run out (a create that lands late)."""
        still = []
        for item in self.pending:
            item[0] -= 1
            if item[0] <= 0:
                self.sessions[item[1]] = item[2]
            else:
                still.append(item)
        self.pending = still
