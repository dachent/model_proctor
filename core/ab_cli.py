#!/usr/bin/env python3
"""The command line of the sprint A/B compare: collect, compare, declare, store.

It lives apart from `core/sprint_ab.py` so the judging code stays readable; the
module re-exports `main`, so `python core/sprint_ab.py store …` is unchanged.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict

import ab_git
import ab_store
import ledger as ledger_module
import sprint_ab
from sprint_ab import (AbRefused, PASS, FAIL, NO_OUTPUT_CHANGE, compare, collect,
                       _load)

def main(argv=None) -> int:
    """`collect`, `compare`, `declare`: one command per step of a sprint's A/B."""
    parser = argparse.ArgumentParser(
        prog="sprint_ab", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    grab = sub.add_parser("collect", help="build the record from evidence")
    grab.add_argument("spec")
    grab.add_argument("--out", required=True)
    grab.add_argument("--git-only", action="store_true")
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
    put.add_argument("--waiver", action="append", default=[],
                     metavar="ITEM=SOURCE")
    write = sub.add_parser("declare", help="a step's declaration file, from its diff")
    write.add_argument("--repo", default=".")
    write.add_argument("--base", required=True)
    write.add_argument("--head", required=True)
    write.add_argument("--pr", required=True)
    write.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "collect":
            record = collect(args.spec, git_only=args.git_only)
            Path(args.out).write_text(json.dumps(record, indent=2) + "\n",
                                      encoding="utf-8")
            print("record written to %s: %d commit(s) from %s, frozen head %s"
                  % (args.out, len(record["git"]["commits"]),
                     record["git"]["base_sha"][:7], record["git"]["frozen_head"][:7]))
            return 0
        if args.command == "compare":
            waivers: Dict[str, str] = {}
            for item in args.waiver:
                key, sep, source = item.partition("=")
                if not sep or not key.strip() or not source.strip():
                    raise AbRefused("waiver_invalid", "--waiver needs ITEM=SOURCE")
                waivers[key.strip()] = source.strip()
            result = compare(args.record, waivers=waivers)
            text = result.brief()
            if args.brief_out:
                Path(args.brief_out).write_text(text + "\n", encoding="utf-8")
            if args.json_out:
                Path(args.json_out).write_text(json.dumps({
                    "verdict": result.verdict, "reason": result.reason,
                    "items": result.items, "undeclared": result.undeclared,
                    "missing_declared": result.missing_declared,
                    "waived": result.waived, "planted": result.planted,
                    "planted_checked": result.planted_checked,
                    "problems": result.problems, "notes": result.notes,
                    "trusted": list(result.trusted)}, indent=2) + "\n",
                    encoding="utf-8")
            print(text)
            if result.verdict == FAIL:
                return 1
            if result.verdict in (PASS, NO_OUTPUT_CHANGE):
                return 0
            return 3
        if args.command == "store":
            import ab_store
            import ledger as ledger_module
            waivers = {}
            for item in args.waiver:
                key, sep, source = item.partition("=")
                if not sep or not key.strip() or not source.strip():
                    raise AbRefused("waiver_invalid", "--waiver needs ITEM=SOURCE")
                waivers[key.strip()] = source.strip()
            record = _load(args.record, "record")
            store_obj = ledger_module.Ledger.open(args.state)
            try:
                done = ab_store.store(record, store_obj, store_obj.connection(),
                                      args.verdict_id, sprint=args.sprint,
                                      waivers=waivers)
            finally:
                store_obj.close()
            print(json.dumps(done))
            return 0
        declared = ab_git.declare(args.repo, args.base, args.head, args.pr,
                                  write=args.write)
        print(json.dumps(declared, indent=2))
        return 0
    except AbRefused as exc:
        print(json.dumps({"refused": exc.code, "detail": exc.detail}),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())