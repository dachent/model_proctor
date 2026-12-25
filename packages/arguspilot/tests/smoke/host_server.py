#!/usr/bin/env python3
"""host_server — the strict fake host as a process of its own (S7b-1).

The governor's `fake` family normally starts `fake_host.FakeHost` inside the
governor process, where a killed governor takes its sessions, queues and turns
with it. The S7b-1 smoke kills the governor on purpose, so the host has to
outlive it: this script runs the same `FakeHost` (the same table checks, the
same envelopes) on its own loopback port, and the governor is given its address
through the `fake_host` config key.

    python host_server.py --port-file <file> --stop-file <file> [--server-id S]
                          [--token T] [--host-version V]

The port file is written atomically once the server is listening:
`{"host": "127.0.0.1", "port": 51234, "server_id": "...", "token": "...",
"host_version": "...", "pid": 1234}`. The process serves until the stop file
exists, then stops the server and exits 0. Nothing here is a second host: the
routes, the table and the answers are `fake_host.FakeHost`'s own.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parents[1]                      # packages/arguspilot/tests/smoke -> tests
_TESTS = _PKG / "tests"
for _path in (_PKG, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import fake_host  # noqa: E402


def _write_atomic(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    temporary.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
    os.replace(str(temporary), str(path))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="host_server")
    parser.add_argument("--port-file", required=True)
    parser.add_argument("--stop-file", required=True)
    parser.add_argument("--server-id", default="srv-fake")
    parser.add_argument("--token", default="tok-fake-0123456789")
    parser.add_argument("--host-version", default="2.10.2")
    args = parser.parse_args(argv)
    host = fake_host.FakeHost(server_id=args.server_id,
                              host_version=args.host_version,
                              token=args.token)
    host.start()
    stop = Path(args.stop_file)
    try:
        _write_atomic(args.port_file,
                      {"host": "127.0.0.1", "port": host.port,
                       "server_id": host.server_id, "token": host.token,
                       "host_version": host.host_version, "pid": os.getpid()})
        while not stop.exists():
            time.sleep(0.02)
    finally:
        host.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
