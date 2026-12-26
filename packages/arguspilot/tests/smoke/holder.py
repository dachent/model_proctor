#!/usr/bin/env python3
"""holder — one held reader of the governor's store, as its own process (S7b).

A read transaction that has read something pins the store's write-ahead log: the
frames written after it cannot be reset by any checkpoint, so the log grows for
as long as the reader lives. That is the reader the write-volume case is written
against.

    python holder.py --db <control.db> --stop <file> [--timeout <seconds>]

Prints one JSON line when the snapshot is open and one when it ends, then exits.
The reader ends when `--stop` appears (the case's own act: "the held reader is
ended"), on the timeout, or on a signal. Nothing is written to the store.

Stdlib only, Python 3.10.
"""
import argparse
import json
import os
import sqlite3
import sys
import time


def main(argv=None):
    parser = argparse.ArgumentParser(prog="holder")
    parser.add_argument("--db", required=True)
    parser.add_argument("--stop", required=True)
    parser.add_argument("--timeout", type=float, default=1800.0)
    args = parser.parse_args(argv)
    conn = sqlite3.connect(args.db)
    conn.isolation_level = None
    try:
        conn.execute("BEGIN")
        row = conn.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) "
                           "FROM events").fetchone()
        print(json.dumps({"held": True, "events": int(row[0]),
                          "seq": int(row[1]), "pid": os.getpid()}),
              flush=True)
        deadline = time.monotonic() + args.timeout
        while not os.path.exists(args.stop):
            if time.monotonic() > deadline:
                break
            time.sleep(0.01)
        conn.execute("ROLLBACK")
        print(json.dumps({"held": False, "why": "the case ended it",
                          "pid": os.getpid()}), flush=True)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
