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
from ab_table import SAME
from sprint_ab import (FAIL, NO_OUTPUT_CHANGE, PASS, AbRefused, Result, _load,
                       collect, compare)


# ---------------------------------------------------------------------------
# what the command prints: the brief and the JSON of one verdict


def render(result: "Result") -> str:
    facts = result.record.get("facts") or {}
    git = facts.get("git") or {}
    manifest = facts.get("manifest") or {}
    runs = facts.get("runs") or {}
    admission = facts.get("admission") or {}
    lines = ["# Sprint %s A/B brief" % result.record.get("sprint"), "",
             "| item | value |", "|---|---|",
             "| base | `%s` (tree `%s`) |"
             % (git.get("base_sha"), git.get("base_tree_sha")),
             "| frozen head | `%s` (tree `%s`) |"
             % (git.get("head_sha"), git.get("head_tree_sha")),
             "| main's saved answer | %s |"
             % ("`%s`" % admission["main_source"]
                if admission.get("main_source") else "none"),
             "| the counted B run | `%s` attempt %s |"
             % ((runs.get("candidate") or {}).get("run_id"),
                (runs.get("candidate") or {}).get("attempt")),
             "| manifest | `%s`, read at the %s |"
             % (manifest.get("path"), manifest.get("source")),
             "| what decides | the pinned check on main and the owner's own "
             "look (AB-1 R17 iii); whoever writes the report, host or summary "
             "files writes the verdict |"]
    out = {sha: row for sha, row in (git.get("attribution") or {}).items()
           if row.get("kind") == "out_of_merge"}
    intakes = sorted(sha for sha, row in (git.get("attribution") or {}).items()
                     if row.get("kind") == "intake")
    lines += ["", "## Intakes of main on the line"]
    lines += ["- none"] if not intakes else ["- `%s`" % sha for sha in intakes]
    if not admission.get("main_source"):
        lines += ["- main_source: none — the spec names no saved answer from the "
                  "host, so a PASS from this record cannot be traced to main; the "
                  "admission step (S11f) enforces the store's refusal of it, see "
                  "docs/steps/S11-inc-B.md for the three tests that store one today."]
    lines += ["", "## Commits outside every pull request"]
    if not out:
        lines.append("- none")
    for sha, row in sorted(out.items()):
        lines.append("- `%s` (a regeneration commit): %s"
                     % (sha, ", ".join("`%s`" % one for one in row.get("files") or [])))
    lines += ["", "## Attempts on the frozen head"]
    if not result.attempts:
        lines.append("- none")
    for one in result.attempts:
        lines.append("- run `%s` %s attempt %d: %s / %s (test step %s / %s)"
                     % (one.get("run_id"), one.get("name"), one.get("attempt"),
                        one.get("status"), one.get("conclusion"),
                        one.get("step_status"), one.get("step_conclusion")))
    others = sorted({one.get("name") for one in (facts.get("host") or {}).get("runs") or []
                     if one.get("name") not in manifest.get("workflows") and
                     one.get("head_sha") == git.get("head_sha")})
    lines += ["", "## Workflows on that head that do not count"]
    lines.append("- " + (", ".join(others) if others else "none"))
    pinned = facts.get("pinned") or {}
    lines += ["", "## Pinned check (its own saved summary)"]
    lines.append("- run `%s` attempt %s on `%s`: %s"
                 % (pinned.get("run_id"), pinned.get("run_attempt"),
                    pinned.get("head_sha"), pinned.get("conclusion")))
    for status, path in pinned.get("changed") or []:
        lines.append("- it printed: %s %s" % (status, path))
    for path in pinned.get("own") or []:
        lines.append("- a file of the pinned check itself: %s" % path)
    lines += ["", "## Declarations"]
    listed = False
    for block in facts.get("declarations") or []:
        if not block.get("entries"):
            continue
        listed = True
        for row in block["entries"]:
            if row.get("kind") == "renamed":
                lines.append("- %s `%s` -> `%s`" % (block["registered"],
                                                   row["from"], row["to"]))
            else:
                lines.append("- %s `%s` %s" % (block["registered"],
                                               row["test"], row["kind"]))
    if not listed:
        lines.append("- none")
    for problem in result.problems:
        lines.append("- problem: %s" % problem)
    for note in result.notes:
        lines.append("- %s" % note)
    if result.items:
        lines += ["", "## Per-item results"]
        for path, item in sorted(result.items.items()):
            if item != SAME:
                lines.append("- `%s`: %s" % (path, item))
    if result.waived:
        lines += ["", "## Waived items"]
        for item, source in sorted(result.waived.items()):
            lines.append("- `%s`: waived, source `%s`" % (item, source))
    if result.suggest:
        lines += ["", "## The line that would declare each of these"]
        for item, kind in sorted(result.suggest.items()):
            lines.append("  " + json.dumps({"test": item, "kind": kind}))
    lines += ["", "## What this verdict takes on trust"]
    lines += ["- %s" % one for one in result.trusted]
    lines += ["", "## Verdict", "", "%s%s"
              % (result.verdict, " (%s)" % result.reason if result.reason else "")]
    return "\n".join(lines)

def payload(result: "Result") -> Dict[str, Any]:
    facts = result.record.get("facts") or {}
    git = facts.get("git") or {}
    admission = facts.get("admission") or {}
    intakes = sorted(sha for sha, row in (git.get("attribution") or {}).items()
                     if row.get("kind") == "intake")
    return {"verdict": result.verdict, "reason": result.reason, "items": result.items,
            "intakes": intakes,
            "main_source": admission.get("main_source") or "none",
            "undeclared": result.undeclared,
            "missing_declared": result.missing_declared,
            "declared": result.declared, "waived": result.waived,
            "planted": result.planted, "planted_checked": result.planted_checked,
            "problems": result.problems, "notes": result.notes,
            "trusted": list(result.trusted)}


def _console() -> None:
    """Whatever this console can encode, the command must never die printing.

    A verdict names files; a name the console cannot encode (Cyrillic under
    cp1252, a lone surrogate) must cost the verdict nothing. One place, for every
    verb and both streams, because `main` is the only writer: the encoding stays
    the console's own and only the error handler changes, so the characters it can
    show are unchanged and the others are escaped rather than raised.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError, TypeError):
            pass


def _waivers(pairs) -> dict:
    waivers = {}
    for item in pairs:
        key, _sep, source = item.rpartition("=")
        if not key.strip() or not source.strip():
            raise AbRefused("waiver_invalid", "--waiver needs ITEM=SOURCE")
        waivers[key.strip()] = source.strip()
    return waivers


def _load_record(path):
    return _load(path, "record_invalid", "the record")


def main(argv=None) -> int:
    """`collect`, `compare`, `declare`, `store`: one command per step of a sprint."""
    _console()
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
    give = sub.add_parser("waivers", help="the owner's waiver list a verdict needs")
    give.add_argument("--from", dest="source", required=True)
    give.add_argument("--source", default="")
    give.add_argument("--out", required=True)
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
            text = render(result)
            if args.brief_out:
                Path(args.brief_out).write_text(text + "\n", encoding="utf-8")
            if args.json_out:
                Path(args.json_out).write_text(
                    json.dumps(payload(result), indent=2) + "\n", encoding="utf-8")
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
        if args.command == "waivers":
            verdict = _load(args.source, "record_invalid", "the verdict")
            if not isinstance(verdict, dict):
                raise AbRefused("record_invalid", "the verdict is not an object")
            items = set(verdict.get("undeclared") or [])
            items |= {one for one, state in (verdict.get("items") or {}).items()
                      if state in ("not_measured", "missing")}
            rows = [{"item": one, "source_id": args.source or ""}
                    for one in sorted(items)]
            Path(args.out).write_text(json.dumps(rows, indent=2) + "\n",
                                      encoding="utf-8")
            print(json.dumps({"waivers": len(rows), "out": args.out,
                              "note": "the owner fills each source_id with one of "
                                      "the comment forms before the compare runs"}))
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
