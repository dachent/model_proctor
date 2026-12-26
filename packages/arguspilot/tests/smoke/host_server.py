#!/usr/bin/env python3
"""host_server — the strict fake host as a process of its own (S7b's smoke).

`fake_host.FakeHost` is a real loopback server; this script serves it from a
process that outlives one governor run, so a governor started as a process of
its own finds the same sessions at its next tick — which is what a restart
leaves behind. It publishes its instance record and bearer in a folder the
`fake` adapter family reads (`fake_host` config key), and it takes the test's
own acts on stdin, one JSON object per line:

    {"call": "state"}                      -> {"sessions": {...}}
    {"call": "finish", "session": "...", "outcome": "completed"}
    {"call": "prompt", "session": "...", "text": "..."}   (a new turn)
    {"call": "stop"}

Every answer is one JSON line on stdout, so a parent drives it with pipes and
nothing else. The host answers only loopback requests with the bearer.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_TESTS = _HERE.parent
_PKG = _TESTS.parent
for _path in (_TESTS, _PKG):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import fake_host  # noqa: E402

TOKEN = "tok-fake-0123456789"


def publish(folder, host):
    """The instance record and the bearer, in `host_instances`' own shape."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    record = {"server_id": host.server_id, "host": "127.0.0.1",
              "port": host.port, "pid": os.getpid(), "product":
              "kimi-code-desktop", "host_version": host.host_version,
              "started_at": time.time(), "heartbeat_at": time.time() * 1000.0}
    temporal = folder / (host.server_id + ".json.tmp")
    temporal.write_text(json.dumps(record, indent=1), encoding="utf-8")
    os.replace(str(temporal), str(folder / (host.server_id + ".json")))
    token = folder / "server.token"
    token.write_text(TOKEN + "\n", encoding="utf-8")
    return record


def state(host):
    rows = {}
    for sid, one in host.sessions.items():
        rows[sid] = {"title": one.get("title"), "activity": one.get("activity"),
                     "metadata": dict(one.get("metadata") or {}),
                     "turns": list(one.get("turns") or ()),
                     "queued": list(one.get("queued") or ()),
                     "running": one.get("turn")}
    return rows


def routes(host):
    """The host's own route counts: how many calls of each kind it served."""
    counts = {}
    for one in host.requests:
        name = one.get("route")
        if name:
            counts[name] = counts.get(name, 0) + 1
    return counts


def snapshot(host):
    """The whole answer one call gives: sessions, route counts, prompts, requests.

    `prompts` is the number of prompts the host was asked to start (the
    `prompt` route), read from the requests it recorded — the host keeps no
    separate counter, and a field that always answered 0 was a lie in the
    reading.
    """
    counts = routes(host)
    return {"ok": True, "sessions": state(host), "routes": counts,
            "prompts": int(counts.get("prompt") or 0),
            "requests": list(host.requests),
            "invalid_answers": list(host.invalid_answers)}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="host_server")
    parser.add_argument("--instances", required=True)
    parser.add_argument("--server-id", default="srv-smoke")
    parser.add_argument("--other-workspace", action="store_true",
                        help="a host that answers with another folder")
    args = parser.parse_args(argv)
    host = fake_host.FakeHost(server_id=args.server_id, host_version="2.11.0",
                              token=TOKEN)
    host.other_workspace = bool(args.other_workspace)
    host.start()
    record = publish(args.instances, host)
    print(json.dumps({"ready": True, "port": record["port"],
                      "server_id": record["server_id"], "pid": os.getpid()}),
          flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            body = json.loads(line)
        except ValueError:
            print(json.dumps({"ok": False, "why": "not JSON"}), flush=True)
            continue
        call = body.get("call")
        if call == "stop":
            print(json.dumps({"ok": True}), flush=True)
            break
        if call in ("state", "snapshot"):
            print(json.dumps(snapshot(host)), flush=True)
            continue
        if call == "finish":
            sid = body.get("session") or body.get("sid")
            turn = host.finish(sid, body.get("outcome") or "completed",
                               error=body.get("error"),
                               end_reason=body.get("end_reason"))
            print(json.dumps({"ok": turn is not None, "ended": turn is not None,
                              "turn": turn, "sessions": state(host)}),
                  flush=True)
            continue
        if call == "age":
            sid = body.get("session")
            one = host.sessions.get(sid)
            if one is None:
                print(json.dumps({"ok": False, "why": "no session"}), flush=True)
                continue
            one["updated_at"] = int(body.get("updated_at") or 0)
            print(json.dumps({"ok": True, "sessions": state(host)}), flush=True)
            continue
        if call == "prompt":
            sid = body.get("session")
            one = host.sessions.get(sid)
            if one is None:
                print(json.dumps({"ok": False, "why": "no session"}), flush=True)
                continue
            prompt_id = body.get("prompt_id") or ("smoke-%d" % (len(host.requests)
                                                               + 1))
            answer = host._prompt(one, prompt_id, {"content": [{"type": "text",
                                                                "text": body.get(
                                                                    "text") or ""}]})
            print(json.dumps({"ok": True, "answer": answer,
                              "sessions": state(host)}), flush=True)
            continue
        if call == "requests":
            print(json.dumps({"ok": True, "requests": host.requests,
                              "invalid_answers": host.invalid_answers}),
                  flush=True)
            continue
        print(json.dumps({"ok": False, "why": "unknown call %r" % (call,)}),
              flush=True)
    host.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
