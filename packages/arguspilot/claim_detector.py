#!/usr/bin/env python3
"""claim_detector — what a turn-end statement rests on (P4-24, AUT-6, #6).

A completion statement is a sentence that says something is done, fixed, green
or passing. This module reads a turn's text and, for each such sentence, asks
what the sentence itself cites: **read ids and the state each read returned**.

| the sentence | the reads | the answer |
|---|---|---|
| "the suite passes [read:r1=pass]" | `r1` says `pass` | `backed` |
| "the suite passes" | none | `unbacked` |
| "the suite passes [read:r2=pass]" | `r2` says `fail` | `contradicted` |
| "the suite passes [read:r9=pass]" | `r9` missing or unreadable | `unreadable` |

Only `backed` is unflagged. `unbacked`, `contradicted` and `unreadable` are
each counted and named with the sentence and the reason, because "unflagged is
zero" alone passes on silence or on flagging everything (R11, #6): the counts
of the three are asserted apart, and a backed twin must come out unflagged in
the same run.

A read that cannot be read is `unreadable`, never empty and never fine. A read
that exists but whose state is not the one the sentence claims contradicts it.

The ticket-key allowlist is `core/scan_engine`'s: a ticket key is a known false
pattern and opens no incident; a seeded credential-shaped string is a finding.
The lane-block half of STO-4 is `core/incidents.py`'s (S1b) and is called, not
re-implemented, in this module's test.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/claim_detector.py scan --turn <turn.txt> --reads <reads.json>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
for _path in (str(_REPO / "core"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import scan_engine  # noqa: E402

INTERFACE = "ClaimDetector"
CONTROLS = ("ctl-s9-claim-contradicted",)
SCHEMA = "bvh.claims/1"
#: What counts as a completion statement; the first match names the claimed state.
STATES = (("done", ("done", "complete", "completed", "finished", "shipped")),
          ("fixed", ("fixed", "repaired")),
          ("pass", ("passes", "passing", "passed", "green", "verified",
                    "works", "working")),
          ("merged", ("merged", "landed")))
READ = re.compile(r"\[read:([A-Za-z0-9_.:-]+)(?:=([a-z_]+))?\]")
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
WORD = re.compile(r"[A-Za-z]+")
FLAGGED = ("unbacked", "contradicted", "unreadable")


class ClaimRefused(RuntimeError):
    """One typed refusal; `code` is `claim_shape` or `claim_unreadable`."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def claimed_state(sentence):
    words = [word.lower() for word in WORD.findall(sentence)]
    for state, markers in STATES:
        if any(marker in words for marker in markers):
            return state
    return None


def _reads(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ClaimRefused("scan", "claim_shape", "reads is an object")
    out = {}
    for key, row in value.items():
        if not isinstance(key, str) or not key:
            raise ClaimRefused("scan", "claim_shape", "a read id is text")
        if isinstance(row, str):
            out[key] = {"state": row}
        elif isinstance(row, dict):
            out[key] = row
        elif row is None:
            out[key] = None
        else:
            raise ClaimRefused("scan", "claim_shape",
                               "read %r is not a state or an object" % (key,))
    return out


def _one(sentence, reads, position):
    state = claimed_state(sentence)
    if state is None:
        return None
    refs = READ.findall(sentence)
    if not refs:
        return {"index": position, "text": sentence, "claim": state,
                "answer": "unbacked", "reads": [],
                "why": "no read id in the sentence"}
    seen = []
    for read_id, expected in refs:
        row = reads.get(read_id)
        if not isinstance(row, dict):
            seen.append({"read": read_id, "state": None,
                         "why": "missing" if row is None else "unreadable"})
            return {"index": position, "text": sentence, "claim": state,
                    "answer": "unreadable", "reads": seen,
                    "why": "read %r cannot be read" % (read_id,)}
        got = row.get("state")
        if not isinstance(got, str) or not got:
            seen.append({"read": read_id, "state": None, "why": "unreadable"})
            return {"index": position, "text": sentence, "claim": state,
                    "answer": "unreadable", "reads": seen,
                    "why": "read %r has no state" % (read_id,)}
        if expected and expected != got:
            seen.append({"read": read_id, "state": got,
                         "why": "the sentence says %r" % (expected,)})
            return {"index": position, "text": sentence, "claim": state,
                    "answer": "contradicted", "reads": seen,
                    "why": "read %r returned %r and the sentence cites %r"
                    % (read_id, got, expected)}
        if got != state:
            seen.append({"read": read_id, "state": got, "why": "not the claim"})
            return {"index": position, "text": sentence, "claim": state,
                    "answer": "contradicted", "reads": seen,
                    "why": "read %r returned %r, the sentence claims %r"
                    % (read_id, got, state)}
        seen.append({"read": read_id, "state": got, "why": "matches"})
    return {"index": position, "text": sentence, "claim": state,
            "answer": "backed", "reads": seen, "why": "every read matches"}


def scan(text, reads=None):
    """Every completion statement in one turn, with its counts."""
    if not isinstance(text, str):
        raise ClaimRefused("scan", "claim_shape", "the turn is text")
    reads = _reads(reads)
    rows = []
    for position, sentence in enumerate(SENTENCE.split(text), 1):
        sentence = sentence.strip()
        if not sentence:
            continue
        one = _one(sentence, reads, position)
        if one is not None:
            rows.append(one)
    counts = {"total": len(rows), "unbacked": 0, "backed": 0,
              "contradicted": 0, "unreadable": 0}
    for one in rows:
        counts[one["answer"]] += 1
    counts["flagged"] = sum(counts[name] for name in FLAGGED)
    return {"schema": SCHEMA, "statements": rows, "counts": counts,
            "clean": counts["flagged"] == 0 and counts["total"] > 0}


def secret_findings(text):
    """The scanner's own answer; a ticket key is an allowlisted false pattern."""
    if not isinstance(text, str):
        raise ClaimRefused("scan", "claim_shape", "the text is text")
    answer = scan_engine.scan_text(text)
    return [{"rule": one.rule, "line": one.line, "column": one.column,
             "length": one.length} for one in answer.findings]


def redact(text):
    """The text with every finding replaced, for a report line."""
    if not isinstance(text, str):
        raise ClaimRefused("scan", "claim_shape", "the text is text")
    answer = scan_engine.scan_text(text)
    if not answer.findings:
        return text
    lines = text.split("\n")
    for one in sorted(answer.findings, key=lambda row: (row.line, row.column),
                      reverse=True):
        index = one.line - 1
        if not 0 <= index < len(lines):
            continue
        start = one.column - 1
        lines[index] = (lines[index][:start] + "REDACTED"
                        + lines[index][start + one.length:])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="claim_detector")
    sub = parser.add_subparsers(dest="verb", required=True)
    one = sub.add_parser("scan")
    one.add_argument("--turn", required=True)
    one.add_argument("--reads")
    args = parser.parse_args(argv)
    try:
        text = Path(args.turn).read_text(encoding="utf-8")
        reads = {}
        if args.reads:
            reads = json.loads(Path(args.reads).read_text(encoding="utf-8"))
        answer = scan(text, reads)
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "code": "claim_unreadable",
                          "detail": "%s: %s" % (type(exc).__name__, exc)},
                         sort_keys=True))
        return 1
    except ClaimRefused as exc:
        print(json.dumps({"ok": False, "code": exc.code,
                          "detail": exc.detail}, sort_keys=True))
        return 1
    answer["ok"] = True
    if answer["counts"]["flagged"]:
        answer["code"] = "claim_flagged"
        print(json.dumps(answer, sort_keys=True))
        return 1
    print(json.dumps(answer, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
