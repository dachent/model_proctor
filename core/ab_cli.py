#!/usr/bin/env python3
"""The command line of the sprint A/B compare: collect, compare, declare, store.

Every command answers a refusal with exit 2 and, as the last line of stderr, one
JSON object `{"refused": code, "detail": ...}`. `compare` exits 0 for PASS or NO
OUTPUT CHANGE, 1 for FAIL, 3 for NOT measured or INCOMPLETE, and writes its JSON
to `--json-out`. `store` runs the compare itself and exits 0 when the verdict is
stored or already there, whatever the verdict.

It lives apart from `core/sprint_ab.py` so the judging code stays readable; the
module re-exports `main`, so `python core/sprint_ab.py store …` is unchanged.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import ab_git
import sprint_ab
from sprint_ab import (FAIL, NO_OUTPUT_CHANGE, PASS, AbRefused, _load, collect,
                       compare)


def _waivers(pairs) -> dict:
    waivers = {}
    for item in pairs:
        key, sep, source = item.partition("=")
        if not sep or not key.strip() or not source.strip():
            raise AbRefused("waiver_invalid", "--waiver needs ITEM=SOURCE")
        waivers[key.strip()] = source.strip()
    return waivers


def _load_record(path):
    return _load(path, "record_invalid", "the record")


def main(argv=None) -> int:
    """`collect`, `compare`, `declare`, `store`: one command per step of a sprint."""
    parser = argparse.ArgumentParser(prog="sprint_ab",
                                     description="the sprint A/B compare (AB-1)")
    sub = parser.add_subparsers(dest="command", required=True)
    grab = sub.add_parser("collect", help="build the record from evidence")
    grab.add_argument("spec")
    grab.add_argument("--out", required=True)
    judge = sub.add_parser("compare", help="judge a collected record")
    judge.add_argument("record")
    judge.add_argument("--brief-out")
    judge.add_argument("--json-out")
    judge.add_argument("--waiver", action="append", default=[], metavar="ITEM=SOURCE")
    put = sub.add_parser("store", help="compare a record and store the verdict")
    put.add_argument("record")
    put.add_argument("--state", required=True)
    put.add_argument("--verdict-id", required=True)
    put.add_argument("--sprint")
    put.add_argument("--waiver", action="append", default=[], metavar="ITEM=SOURCE")
    write = sub.add_parser("declare", help="a step's declaration file, from its diff")
    write.add_argument("--repo", default=".")
    write.add_argument("--base", required=True)
    write.add_argument("--head", required=True)
    write.add_argument("--pr", required=True)
    write.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "collect":
            record = collect(args.spec)
            Path(args.out).write_text(json.dumps(record, indent=2) + "\n",
                                      encoding="utf-8")
            print("record written to %s: %d commit(s) from %s, frozen head %s"
                  % (args.out, len(record["facts"]["git"]["commits"]),
                     record["facts"]["git"]["base_sha"][:7],
                     record["facts"]["git"]["head_sha"][:7]))
            return 0
        if args.command == "compare":
            result = compare(args.record, waivers=_waivers(args.waiver) or None)
            text = result.brief()
            if args.brief_out:
                Path(args.brief_out).write_text(text + "\n", encoding="utf-8")
            if args.json_out:
                Path(args.json_out).write_text(
                    json.dumps(result.payload(), indent=2) + "\n", encoding="utf-8")
            print(text)
            if result.verdict == FAIL:
                return 1
            if result.verdict in (PASS, NO_OUTPUT_CHANGE):
                return 0
            return 3
        if args.command == "store":
            import ab_store
            import interfaces as ifc
            import ledger as ledger_module

            record = _load_record(args.record)
            if not Path(args.state).is_file():
                raise AbRefused("store_missing", "no store at %s" % args.state)
            store = ledger_module.Ledger.open(args.state)
            try:
                done = ab_store.store(record, store, store.connection(),
                                      args.verdict_id, sprint=args.sprint,
                                      waivers=_waivers(args.waiver) or None)
            except ifc.InterfaceRefused as exc:
                raise AbRefused(exc.code, str(exc.detail or exc)) from None
            finally:
                store.close()
            print(json.dumps(done))
            return 0
        declared = ab_git.declare(args.repo, args.base, args.head, args.pr)
        path = Path(args.repo) / declared["path"]
        if args.write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(declared["rows"], indent=2) + "\n",
                            encoding="utf-8")
        print(json.dumps({"pr": declared["pr"], "path": declared["path"],
                          "written": bool(args.write), "rows": declared["rows"],
                          "note": "this file holds what git can see: files added, "
                                  "changed, dropped or renamed, and the test ids that "
                                  "went away or appeared. It cannot see skips: a pass "
                                  "turned into skip, or a new test that skips, is a "
                                  "row `newly_skipped` for that id, written by hand."},
                         indent=2))
        return 0
    except AbRefused as exc:
        print(json.dumps({"refused": exc.code, "detail": exc.detail}),
              file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(json.dumps({"refused": "schema_refused", "detail": str(exc)}),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
