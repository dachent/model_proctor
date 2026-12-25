#!/usr/bin/env python3
"""hostserver — the strict fake host as its own server process (S7b smoke).

`fake_host.FakeHost` is the repository's strict fake: it serves the calls of
`host_api_table.json`, checks every request and every answer against the table,
and answers in the host's envelope. This script runs it as the **other process**
a smoke case needs: it writes the instance record and the bearer file the
shipped `host_instances` reader expects, and it takes small operations from a
control folder so the case can end a turn, restart the host or ask for a
snapshot.

    python hostserver.py --root <folder> [--server-id <id>]

`<folder>/instances/<id>.json` and `<folder>/host.token` are the published
record. `<folder>/control/<name>.json` with `{"op": ...}` is one operation; the
answer is written to `<folder>/control/<name>.ack`:

| op | what it does |
|---|---|
| `finish` | end every running turn (the lane goes idle) |
| `finish_one` | end one running turn, the lowest session id first |
| `delete` | drop one session from the host (`sid`) |
| `restart` | the host's own restart: a new `server_id`, the same sessions |
| `snapshot` | write `<folder>/state.json` and acknowledge |
| `stop` | shut the server down |

`state.json` is what a case reads to say what the host holds: every session's
title, activity, queued prompts and turns, the prompts sent, and the route
counts of every request it served (so "nobody was cancelled" is a count, not an
opinion).

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_TESTS = _HERE.parent
_PKG = _TESTS.parent
_CORE = _PKG.parents[1] / "core"
for _path in (str(_CORE), str(_PKG), str(_TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import fake_host  # noqa: E402

TOKEN = "tok-smoke-0123456789"
POLL_SECONDS = 0.02


def _write(path, body):
    temporary = Path(str(path) + ".tmp")
    temporary.write_text(json.dumps(body, indent=1, sort_keys=True),
                         encoding="utf-8")
    os.replace(str(temporary), str(path))


def snapshot(host, server_id, root):
    routes = {}
    for one in host.requests:
        routes[one["route"]] = routes.get(one["route"], 0) + 1
    sessions = {}
    for sid, one in host.sessions.items():
        sessions[sid] = {"title": one["title"],
                         "activity": one["activity"],
                         "queued": len(one["queued"]),
                         "turns": len(one["turns"]),
                         "running": bool(one.get("turn")),
                         "metadata": one.get("metadata") or {}}
    return {"server_id": server_id, "port": host.port,
            "sessions": sessions, "prompts": len(host._prompts_seen),
            "routes": routes, "creates": host.creates, "lists": host.lists,
            "invalid_answers": host.invalid_answers,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S")}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hostserver")
    parser.add_argument("--root", required=True)
    parser.add_argument("--server-id", default="srv-smoke")
    args = parser.parse_args(argv)
    root = Path(args.root)
    (root / "instances").mkdir(parents=True, exist_ok=True)
    (root / "control").mkdir(parents=True, exist_ok=True)
    host = fake_host.FakeHost(server_id=args.server_id, host_version="2.10.2",
                              token=TOKEN)
    host._prompts_seen = set()
    real_prompt = host._prompt

    def counting_prompt(one, prompt_id, body):
        host._prompts_seen.add(prompt_id)
        return real_prompt(one, prompt_id, body)

    host._prompt = counting_prompt
    host.start()
    (root / "host.token").write_text(TOKEN, encoding="utf-8")
    _write(root / "instances" / ("%s.json" % args.server_id), {
        "server_id": args.server_id, "host": "127.0.0.1", "port": host.port,
        "pid": os.getpid(), "host_version": "2.10.2",
        "product": "kimi-code-desktop",
        "started_at": int(time.time() * 1000),
        "heartbeat_at": int(time.time() * 1000)})
    _write(root / "state.json", snapshot(host, args.server_id, root))
    print(json.dumps({"ready": True, "port": host.port, "pid": os.getpid()}),
          flush=True)
    try:
        while True:
            for entry in sorted((root / "control").glob("*.json")):
                try:
                    body = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                op = (body or {}).get("op")
                answer = {"op": op, "ok": True}
                if op == "finish":
                    wanted = [body["sid"]] if body.get("sid") \
                        else list(host.sessions)
                    answer["ended"] = [sid for sid in wanted
                                       if host.finish(sid) is not None]
                elif op == "finish_one":
                    ended = []
                    for sid in sorted(host.sessions):
                        if host.finish(sid) is not None:
                            ended.append(sid)
                            break
                    answer["ended"] = ended
                elif op == "delete":
                    sid = body.get("sid")
                    answer["gone"] = sid in host.sessions
                    host.delete(sid)
                elif op == "restart":
                    args.server_id = host.restart()
                    answer["server_id"] = args.server_id
                elif op == "snapshot":
                    pass
                elif op == "stop":
                    answer["stopping"] = True
                _write(root / "state.json",
                       snapshot(host, args.server_id, root))
                try:
                    entry.unlink()
                except OSError:
                    pass
                _write(Path(str(entry) + ".ack"), answer)
                if op == "stop":
                    return 0
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        return 0
    finally:
        host.stop()


if __name__ == "__main__":
    sys.exit(main())
