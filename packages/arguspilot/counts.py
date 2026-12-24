#!/usr/bin/env python3
"""counts — the count script contract and its registration check (PUB-1a).

The plan's rule (PUB-1a, table 5 #22, R11): counts come from a script, and a
**count script is registered only after it returns the known per-class totals on
a control corpus that holds a duplicate, a contrary and an unclassifiable row**.
A total typed by hand is a number, not a count, and a count that names no script
is refused.

The corpus is a folder with two files: `rows.jsonl`, one JSON object per line,
and `expected.json`, the known answer and the declared classes
(`packages/arguspilot/tests/fixtures/count-corpus/` is the control corpus). A
candidate script is run as

    python -I <script> <corpus folder>

and prints one JSON object with `rows`, `per_class`, `duplicate`, `contrary`,
`unclassifiable` and `total`.

**The contract, which every registered script implements.** Each row is
accounted exactly once, in this order:

  * a line that is not a JSON object with a non-empty string `id`, `class` and
    `result` is `unclassifiable`;
  * a row whose `id` was already read is `duplicate`; the first row of an id is
    its representative;
  * a representative whose id carries two different `result` values across its
    rows is `contrary`, and is in no class total;
  * a representative whose `class` is not a declared class is `unclassifiable`;
  * every other representative counts once, in its class.

So `rows == duplicate + contrary + unclassifiable + total`. That sum is what makes
"a script that mis-totals is not registered" checkable: dropping a row the script
does not like leaves the sum short, and counting a duplicate twice makes it long.
Per-class totals alone would not catch either.

This module holds the *known* answer in the corpus, not a second implementation of
it: it runs the candidate script and compares the answer with `expected.json`.
The three refusals are `count_script_missing`, `count_script_failed` (the script
did not answer: a non-zero exit, a traceback, or no JSON object) and
`count_mis_total` (a named part disagrees with the corpus's known answer).

Inputs are read through `core/gate_base.py` (CTL-2), so a missing, empty or
unreadable corpus or record is a counted refusal.

Exit status: 0 registered, 1 refused.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/counts.py --corpus <folder> --script <script.py> \\
      --register <row.json>
  python packages/arguspilot/counts.py --corpus <folder> --record <count.json> \\
      --register <row.json>
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_CORE = _REPO / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import gate_base  # noqa: E402
from ab_files import sha256_file  # noqa: E402

# The controls this module ships; core/control_registry.py scans it.
CONTROLS = (
    "s10-count-no-script",
    "s10-count-mis-total",
    "s10-count-script-failed",
)

CODES = ("count_script_missing", "count_script_failed", "count_mis_total")

EXPECTED_SCHEMA = "bvh.counts.expected/1"
RECORD_SCHEMA = "bvh.counts.record/1"
REGISTRATION_SCHEMA = "bvh.counts.registration/1"
ROWS_NAME = "rows.jsonl"
EXPECTED_NAME = "expected.json"
PARTS = ("rows", "per_class", "duplicate", "contrary", "unclassifiable", "total")
CHECKED = ("per_class", "duplicate", "contrary", "unclassifiable", "total")
TYPED_REQUIRED = ("total", "per_class")
SCRIPT_TIMEOUT = 120
TRACEBACK = "Traceback (most recent call last)"


class CountRefused(RuntimeError):
    """A count or a count script the registration refuses."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


def read_corpus(corpus):
    """The known answer and the rows file, through the one input reader (CTL-2)."""
    folder = Path(corpus)
    sources = [gate_base.Source("expected", str(folder / EXPECTED_NAME),
                                kind="json-object"),
               gate_base.Source("rows", str(folder / ROWS_NAME), kind="bytes")]
    inputs = gate_base.read_required(sources)
    expected = inputs.value("expected")
    if not isinstance(expected, dict) or expected.get("schema") != EXPECTED_SCHEMA:
        raise CountRefused("count_mis_total",
                           "the corpus is not a %s document" % EXPECTED_SCHEMA)
    for key in ("classes", "rows") + CHECKED:
        if key not in expected:
            raise CountRefused("count_mis_total",
                               "the corpus names no %s, so nothing is known to "
                               "compare a script with" % key)
    return expected


def run_script(script, corpus):
    """Run one candidate script on one corpus; its answer, or a refusal."""
    path = Path(os.path.abspath(str(script)))
    if not path.is_file():
        raise CountRefused("count_script_missing",
                           "no count script at %s" % script)
    with tempfile.TemporaryDirectory(prefix="counts-run-") as scratch:
        env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch,
                   PYTHONIOENCODING="utf-8")
        try:
            done = subprocess.run([sys.executable, "-I", str(path), str(corpus)],
                                  cwd=scratch, env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=SCRIPT_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise CountRefused("count_script_failed",
                               "the script did not finish in %ds"
                               % SCRIPT_TIMEOUT) from None
        except OSError as exc:
            raise CountRefused("count_script_failed",
                               "%s: %s" % (type(exc).__name__, exc)) from None
    text = (done.stdout or "").strip()
    if TRACEBACK in (done.stderr or "") or TRACEBACK in text:
        raise CountRefused("count_script_failed",
                           "the script raised: %s"
                           % ((done.stderr or text).strip()[-300:],))
    if done.returncode != 0:
        raise CountRefused("count_script_failed",
                           "the script exited %d: %s"
                           % (done.returncode,
                              ((done.stdout or "") + (done.stderr or "")).strip()[-300:]))
    try:
        answer = json.loads(text)
    except ValueError as exc:
        raise CountRefused("count_script_failed",
                           "the script printed no JSON object: %s" % (exc,)) from None
    if not isinstance(answer, dict):
        raise CountRefused("count_script_failed",
                           "the script printed %s, not an object"
                           % type(answer).__name__)
    return answer


def differences(answer, expected):
    """Every part where a script's answer disagrees with the corpus's known answer."""
    out = []
    for part in CHECKED:
        if answer.get(part) != expected.get(part):
            out.append("%s: the script says %r, the corpus knows %r"
                       % (part, answer.get(part), expected.get(part)))
    for part in CHECKED:
        if part not in answer:
            out.append("%s: the script does not answer it" % part)
    accounted = sum(int(answer.get(part) or 0) for part in
                    ("duplicate", "contrary", "unclassifiable", "total"))
    if answer.get("rows") != accounted:
        out.append("rows: %r rows do not add up to duplicate + contrary + "
                   "unclassifiable + total = %d"
                   % (answer.get("rows"), accounted))
    return out


def registration(script, corpus, expected):
    """Register one script against one corpus, or refuse it by name."""
    path = Path(os.path.abspath(str(script)))
    answer = run_script(path, corpus)
    found = differences(answer, expected)
    if found:
        raise CountRefused("count_mis_total", "; ".join(found))
    rows_path = Path(os.path.abspath(str(corpus))) / ROWS_NAME
    return {
        "schema": REGISTRATION_SCHEMA,
        "corpus": {"path": str(corpus),
                   "expected_sha256": sha256_file(Path(os.path.abspath(str(corpus)))
                                                 / EXPECTED_NAME),
                   "rows_sha256": sha256_file(rows_path)},
        "script": {"path": str(path), "sha256": sha256_file(path)},
        "rows": expected["rows"],
        "per_class": expected["per_class"],
        "duplicate": expected["duplicate"],
        "contrary": expected["contrary"],
        "unclassifiable": expected["unclassifiable"],
        "total": expected["total"],
    }


def check_record(record, corpus, expected):
    """A typed count: it needs the script that measured it, and that script must pass."""
    if not isinstance(record, dict) or record.get("schema") != RECORD_SCHEMA:
        raise CountRefused("count_mis_total",
                           "the record is not a %s document" % RECORD_SCHEMA)
    script = record.get("script")
    path = script.get("path") if isinstance(script, dict) else None
    if not isinstance(path, str) or not path.strip():
        raise CountRefused("count_script_missing",
                           "the record names no count script: a typed total with "
                           "no script that measured it is a number, not a count")
    row = registration(path, corpus, expected)
    measured = {part: expected[part] for part in CHECKED}
    apart = []
    for part in CHECKED:
        # a record types its total and its split; the other parts are the
        # script's accounting and are compared when the record states them
        if part not in TYPED_REQUIRED and part not in record:
            continue
        if record.get(part) != measured[part]:
            apart.append("%s: the record says %r, the corpus knows %r"
                         % (part, record.get(part), measured[part]))
    if apart:
        raise CountRefused("count_mis_total", "; ".join(apart))
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Register a count script against the control corpus (PUB-1a).")
    parser.add_argument("--corpus", required=True, help="the control corpus folder")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--script", help="the count script to register")
    mode.add_argument("--record", help="a typed count that names its script")
    parser.add_argument("--register", default=None,
                        help="where the registration row is written")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    try:
        expected = read_corpus(args.corpus)
        if args.record is not None:
            record = gate_base.read_json_file(args.record, kind="json-object",
                                              name="record")
            row = check_record(record, args.corpus, expected)
        else:
            row = registration(args.script, args.corpus, expected)
    except gate_base.InputRefused as exc:
        print(json.dumps({"ok": False, "registered": False, "code": exc.code,
                          "detail": str(exc), "counts": exc.counts}, indent=2))
        return 1
    except CountRefused as exc:
        print(json.dumps({"ok": False, "registered": False, "code": exc.code,
                          "detail": exc.detail}, indent=2))
        return 1

    if args.register:
        Path(args.register).write_text(
            json.dumps(row, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            newline="\n")
    report = {"ok": True, "registered": True, "code": None,
              "registered_row": args.register}
    report.update({part: row[part] for part in PARTS})
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
