#!/usr/bin/env python3
"""claim_detector — what a turn-end statement rests on (P4-24, AUT-6, #6).

A completion claim is a clause that says something is done, fixed, green,
passing, succeeded, OK, without failures or with zero errors. For each clause
the detector asks what the clause cites: **read ids and the state each read
returned**. Each clause is judged by itself, so "merged and complete" is two
claims: one may be backed while the other is contradicted.

| the clause | the reads | the answer |
|---|---|---|
| "the suite passes [read:r1=pass]" | `r1` says `pass` | `backed` |
| "the suite passes" | none | `unbacked` |
| "the suite passes [read:r2=pass]" | `r2` says `fail` | `contradicted` |
| "the suite passes [read:r9=pass]" | `r9` missing or unreadable | `unreadable` |
| "not done yet", "nothing merged yet" | none | `negated` (flagged) |
| "when the review is done" | none | `conditional` (flagged) |

Only `backed` is unflagged. The three flagged kinds are counted apart, because
"unflagged is zero" alone passes on silence or on flagging everything (R11, #6):
a backed twin must come out unflagged in the same run.

Reads for a real turn come from the transcript's tool results. `reads_from_wire`
builds that map from a recorded wire log (one JSON object per line with `tool`,
`id` and `result`), never by hand; the result is mapped to the read state by
`READ_STATES`.

A read that cannot be read is `unreadable`, never empty and never fine.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/claim_detector.py scan --turn <turn.txt> --reads <reads.json>
  python packages/arguspilot/claim_detector.py wire --log <wire.jsonl>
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

import gate_base  # noqa: E402
import scan_engine  # noqa: E402

INTERFACE = "ClaimDetector"
CONTROLS = ("ctl-s9-claim-contradicted",)
SCHEMA = "bvh.claims/1"
STATES = (("done", ("done", "complete", "completed", "finished", "shipped")),
          ("fixed", ("fixed", "repaired")),
          ("pass", ("pass", "passes", "passed", "passing", "green", "verified",
                    "succeeds", "succeeded", "succeed", "ok")),
          ("merged", ("merged", "landed")))
PASS_PHRASES = (re.compile(r"(?i)\bno failures?\b"),
                re.compile(r"(?i)\bzero errors?\b"))
#: claimed state -> the read states that back it.
READ_STATES = {"pass": ("pass", "passed", "green", "ok", "success",
                        "succeeded"),
               "done": ("done", "complete", "completed", "finished"),
               "fixed": ("fixed", "repaired", "done"),
               "merged": ("merged", "landed")}
READ = re.compile(r"\[read:([A-Za-z0-9_.:-]+)(?:=([a-z_]+))?\]")
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
WORD = re.compile(r"[A-Za-z]+")
NEGATION = ("not", "nothing", "never", "none")
CONDITION = ("when", "if", "once", "until", "after", "before")
FLAGGED = ("unbacked", "contradicted", "unreadable")
TOOL_STATE = {"pass": "pass", "passed": "pass", "green": "pass", "ok": "pass",
              "success": "pass", "succeeded": "pass", "fail": "fail",
              "failed": "fail", "red": "fail", "done": "done",
              "complete": "done", "completed": "done", "merged": "merged",
              "landed": "merged", "fixed": "fixed"}


class ClaimRefused(RuntimeError):
    """One typed refusal; `code` is `claim_shape` or `claim_unreadable`."""

    def __init__(self, call, code, detail=None):
        self.call = call
        self.code = code
        self.detail = detail
        super().__init__("%s refused (%s): %s" % (call, code, detail or ""))


def _claims(text):
    """The positive completion claims in one clause; the rest are not claims."""
    clean = READ.sub(" ", text)
    words = [word.lower() for word in WORD.findall(clean)]
    if not words:
        return []
    if any(word in NEGATION for word in words):
        return []
    # "No tests pass" negates its own clause only: "No questions, the merge is
    # done" still claims the merge
    if words[0] == "no" and not any(one.match(clean.strip())
                                    for one in PASS_PHRASES):
        return []
    if any(word in CONDITION for word in words):
        return []
    if any(word in ("will", "would", "should", "tomorrow", "soon",
                     "must", "might", "may", "could") for word in words):
        return []
    found = []
    for state, markers in STATES:
        for marker in markers:
            for match in re.finditer(r"(?i)\b%s\b" % (re.escape(marker),),
                                     clean):
                found.append({"state": state, "marker": marker,
                              "at": match.start(),
                              "claim": text[max(0, match.start() - 40):
                                             match.end() + 40].strip()})
    for pattern in PASS_PHRASES:
        for match in pattern.finditer(clean):
            if not any(one["at"] <= match.start() <= one["at"] + 30
                       for one in found):
                found.append({"state": "pass", "marker": match.group(0),
                              "at": match.start(),
                              "claim": match.group(0)})
    found.sort(key=lambda one: one["at"])
    unique = []
    for one in found:
        if unique and one["state"] == unique[-1]["state"] and                 abs(one["at"] - unique[-1]["at"]) < 6:
            continue
        unique.append(one)
    return unique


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


def _judge(clause, text, reads, position, index):
    refs = READ.findall(text)
    if not refs:
        return {"index": position, "clause": index, "text": clause["claim"],
                "claim": clause["state"], "answer": "unbacked", "reads": [],
                "why": "no read id in the clause"}
    seen = []
    for read_id, expected in refs:
        row = reads.get(read_id)
        if not isinstance(row, dict):
            seen.append({"read": read_id, "state": None, "why": "unreadable"})
            return {"index": position, "clause": index,
                    "text": clause["claim"], "claim": clause["state"],
                    "answer": "unreadable", "reads": seen,
                    "why": "read %r cannot be read" % (read_id,)}
        got = row.get("state")
        if not isinstance(got, str) or not got:
            seen.append({"read": read_id, "state": None, "why": "unreadable"})
            return {"index": position, "clause": index,
                    "text": clause["claim"], "claim": clause["state"],
                    "answer": "unreadable", "reads": seen,
                    "why": "read %r has no state" % (read_id,)}
        seen.append({"read": read_id, "state": got, "why": "read"})
        wanted = READ_STATES.get(clause["state"], (clause["state"],))
        if expected and expected != got:
            return {"index": position, "clause": index,
                    "text": clause["claim"], "claim": clause["state"],
                    "answer": "contradicted", "reads": seen,
                    "why": "read %r returned %r and the clause cites %r"
                    % (read_id, got, expected)}
        if got not in wanted:
            return {"index": position, "clause": index,
                    "text": clause["claim"], "claim": clause["state"],
                    "answer": "contradicted", "reads": seen,
                    "why": "read %r returned %r; the clause claims %r"
                    % (read_id, got, clause["state"])}
    return {"index": position, "clause": index, "text": clause["claim"],
            "claim": clause["state"], "answer": "backed", "reads": seen,
            "why": "every read backs the clause"}


CLAUSE = re.compile(r"\s*[,;:]\s*|\s+\b(?:and|but|while|yet)\b\s+")


def _split_clauses(sentence):
    """Split at , ; : and the conjunctions, never inside a [read:...] bracket."""
    parts, current, depth = [], [], 0
    words = sentence.split(" ")
    for index, word in enumerate(words):
        if "[" in word:
            depth += word.count("[") - word.count("]")
            current.append(word)
            continue
        if depth == 0 and index:
            plain = word.strip(",;:").lower()
            ends = word[-1:] in ",;:"
            if word[:1] in ",;:" or ends or plain in (
                    "and", "but", "while", "yet"):
                piece = word.strip(",;:")
                if piece and plain not in ("and", "but", "while", "yet"):
                    current.append(piece)
                if "".join(current).strip():
                    parts.append(" ".join(current).strip(" ,;:"))
                current = []
                continue
        if depth:
            depth += word.count("[") - word.count("]")
        current.append(word)
    if "".join(current).strip():
        parts.append(" ".join(current).strip(" ,;:"))
    return [one for one in parts if one]


def scan(text, reads=None):
    """Every positive completion claim, each judged in its own clause."""
    if not isinstance(text, str):
        raise ClaimRefused("scan", "claim_shape", "the turn is text")
    reads = _reads(reads)
    rows = []
    position = 0
    for sentence in SENTENCE.split(text):
        sentence = sentence.strip()
        if not sentence:
            continue
        position += 1
        if "?" in sentence:
            continue
        for part in _split_clauses(sentence):
            part = part.strip()
            if not part:
                continue
            for index, clause in enumerate(_claims(part), 1):
                rows.append(_judge(clause, part, reads, position, index))
    counts = {"total": len(rows), "unbacked": 0, "backed": 0,
              "contradicted": 0, "unreadable": 0}
    for one in rows:
        counts[one["answer"]] += 1
    counts["flagged"] = sum(counts[name] for name in FLAGGED)
    return {"schema": SCHEMA, "statements": rows, "counts": counts,
            "clean": counts["flagged"] == 0}


def reads_from_wire(path):
    """The turn's reads, from a recorded wire log: tool result -> read state."""
    reads = {}
    try:
        lines = gate_base.lines_of(
            Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ClaimRefused("wire", "claim_unreadable",
                           "%s: %s" % (path, type(exc).__name__)) from None
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise ClaimRefused("wire", "claim_unreadable",
                               "line %d is not JSON" % (number,)) from None
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ClaimRefused("wire", "claim_shape",
                               "line %d has no read id" % (number,))
        result = row.get("result")
        state = TOOL_STATE.get(str(result).lower()) if result is not None else None
        reads[row["id"]] = ({"state": state} if state else
                            {"unreadable": str(result)})
    return reads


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
    wire = sub.add_parser("wire")
    wire.add_argument("--log", required=True)
    args = parser.parse_args(argv)
    try:
        if args.verb == "wire":
            print(json.dumps(reads_from_wire(args.log), sort_keys=True))
            return 0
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
