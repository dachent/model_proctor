#!/usr/bin/env python3
"""counts — the count script contract and its registration check (PUB-1a).

The plan's rule (PUB-1a, table 5 #22, R11): counts come from a script, and a
**count script is registered only after it returns the known per-class totals on
a control corpus that holds a duplicate, a contrary and an unclassifiable row**.
A total typed by hand is a number, not a count, and a count that names no script
is refused.

**The control corpus.** A folder with `rows.jsonl` (one JSON object per line),
`classes.txt` (one declared class per line) and `expected.json`, the known answer.
The tool itself refuses a corpus that does not hold all three awkward shapes
(`count_corpus_unfit`): a corpus that cannot tell a miscounting script from a
counting one proves nothing. The candidate is handed `rows.jsonl` and
`classes.txt` and never `expected.json`: the answer is not a hint.

**The contract every registered script implements.** Each row is accounted
exactly once, in this order:

  * a line that is not a JSON object with a non-empty string `id`, `class` and
    `result` is `unclassifiable`;
  * a row whose `id` was already read is `duplicate`; the first row of an id is
    its representative;
  * a representative whose id carries two different `result` values across its
    rows is `contrary`, and is in no class total;
  * a representative whose `class` is not a declared class is `unclassifiable`;
  * every other representative counts once, in its class.

So `rows == duplicate + contrary + unclassifiable + total`, always. The script is

    python -I <script> <rows.jsonl> <classes.txt>

and prints one JSON object with `rows`, `per_class`, `duplicate`, `contrary`,
`unclassifiable`, `total`.

**Registering, and a project's own count.** First the script against the corpus:
its answer must equal the corpus's known answer. A count record then names that
script and its own rows, and the record's total and per-class split must equal
*that script's answer on those rows* — the corpus proves the script counts, the
project's rows are what gets counted. A project total is never compared with the
corpus's.

Every path is made absolute before the child starts. Refusals are typed:
`count_corpus_unfit`, `count_script_missing`, `count_script_failed` (the script
did not answer, or answered something that is not a count) and `count_mis_total`.

Exit status: 0 registered, 1 refused.

Stdlib only, Python 3.10.

CLI:
  python packages/arguspilot/counts.py --corpus <folder> --script <script.py> \\
      --register <row.json>
  python packages/arguspilot/counts.py --corpus <folder> --record <count.json> \\
      --register <row.json>
"""
import argparse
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
    "s10-count-corpus-unfit",
)

CODES = ("count_corpus_unfit", "count_script_missing", "count_script_failed",
         "count_mis_total")

EXPECTED_SCHEMA = "bvh.counts.expected/1"
RECORD_SCHEMA = "bvh.counts.record/1"
REGISTRATION_SCHEMA = "bvh.counts.registration/1"
ROWS_NAME = "rows.jsonl"
CLASSES_NAME = "classes.txt"
EXPECTED_NAME = "expected.json"
SHAPES = ("duplicate", "contrary", "unclassifiable")
CHECKED = ("per_class", "duplicate", "contrary", "unclassifiable", "total")
TYPED_REQUIRED = ("total", "per_class")
SCRIPT_TIMEOUT = 180
TRACEBACK = "Traceback (most recent call last)"


class Refused(RuntimeError):
    """One typed refusal; `code` is the report's answer and the seed's code."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _absolute(path):
    return Path(os.path.abspath(str(path)))


def _counts(value, what):
    """An answer field that must be a whole number, or a typed refusal."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise Refused("count_script_failed",
                      "%s is %r; a count is a whole number" % (what, value))
    return value


def read_corpus(corpus):
    """(folder, classes, rows, expected) with the corpus fit to judge a script."""
    folder = _absolute(corpus)
    sources = [gate_base.Source("expected", str(folder / EXPECTED_NAME),
                                kind="json-object"),
               gate_base.Source("rows", str(folder / ROWS_NAME), kind="bytes"),
               gate_base.Source("classes", str(folder / CLASSES_NAME), kind="bytes")]
    inputs = gate_base.read_required(sources)
    expected = inputs.value("expected")
    classes_text = (folder / CLASSES_NAME).read_text(encoding="utf-8")
    classes = [line.strip() for line in classes_text.splitlines() if line.strip()]
    if not isinstance(expected, dict) or expected.get("schema") != EXPECTED_SCHEMA:
        raise Refused("count_corpus_unfit",
                      "the corpus is not a %s document" % EXPECTED_SCHEMA)
    if sorted(expected.get("classes") or []) != sorted(classes):
        raise Refused("count_corpus_unfit",
                      "%s and the corpus document name different classes"
                      % CLASSES_NAME)
    for key in ("rows",) + CHECKED:
        if key not in expected:
            raise Refused("count_corpus_unfit",
                          "the corpus names no %s, so nothing is known to compare "
                          "a script with" % key)
    short = [shape for shape in SHAPES
             if _counts(expected[shape], "the corpus's %s" % shape) < 1]
    if short:
        raise Refused("count_corpus_unfit",
                      "the corpus holds no %s row; a corpus that cannot tell a "
                      "miscounting script from a counting one proves nothing"
                      % " and no ".join(short))
    accounted = sum(expected[part] for part in
                    ("duplicate", "contrary", "unclassifiable", "total"))
    if accounted != expected["rows"]:
        raise Refused("count_corpus_unfit",
                      "the corpus's own answer does not add up: %d rows, %d "
                      "accounted" % (expected["rows"], accounted))
    return folder, classes, folder / ROWS_NAME, expected


def run_script(script, rows, classes):
    """One candidate script's answer on one rows file; a typed refusal otherwise."""
    path = _absolute(script)
    if not path.is_file():
        raise Refused("count_script_missing", "no count script at %s" % script)
    work = tempfile.mkdtemp(prefix="counts-run-")
    classes_file = Path(work) / CLASSES_NAME
    classes_file.write_text("\n".join(classes) + "\n", encoding="utf-8",
                            newline="\n")
    env = dict(os.environ, TEMP=work, TMP=work, TMPDIR=work,
               PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    try:
        done = subprocess.run([sys.executable, "-I", "-B", str(path),
                               str(_absolute(rows)), str(classes_file)],
                              cwd=work, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=SCRIPT_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Refused("count_script_failed",
                      "the script did not finish in %ds" % SCRIPT_TIMEOUT) from None
    except OSError as exc:
        raise Refused("count_script_failed",
                      "%s: %s" % (type(exc).__name__, exc)) from None
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    text = (done.stdout or "").strip()
    if TRACEBACK in (done.stderr or "") or TRACEBACK in text:
        raise Refused("count_script_failed",
                      "the script raised: %s"
                      % ((done.stderr or text).strip()[-300:],))
    if done.returncode != 0:
        raise Refused("count_script_failed",
                      "the script exited %d: %s"
                      % (done.returncode,
                         ((done.stdout or "") + (done.stderr or "")).strip()[-300:]))
    try:
        answer = json.loads(text)
    except ValueError as exc:
        raise Refused("count_script_failed",
                      "the script printed no JSON object: %s" % (exc,)) from None
    if not isinstance(answer, dict):
        raise Refused("count_script_failed",
                      "the script printed %s, not an object"
                      % type(answer).__name__)
    per_class = answer.get("per_class")
    if not isinstance(per_class, dict):
        raise Refused("count_script_failed",
                      "the script's per_class is %r, not a mapping of class to "
                      "count" % (per_class,))
    for name, value in per_class.items():
        if not isinstance(name, str):
            raise Refused("count_script_failed",
                          "the script names a class that is not text")
        _counts(value, "per_class[%r]" % name)
    for part in ("rows", "duplicate", "contrary", "unclassifiable", "total"):
        if part not in answer:
            raise Refused("count_script_failed",
                          "the script does not answer %s" % part)
        _counts(answer[part], part)
    return answer


def differences(answer, expected):
    out = []
    for part in CHECKED:
        if answer.get(part) != expected.get(part):
            out.append("%s: the script says %r, the corpus knows %r"
                       % (part, answer.get(part), expected.get(part)))
    accounted = sum(answer.get(part) or 0 for part in
                    ("duplicate", "contrary", "unclassifiable", "total"))
    if answer.get("rows") != accounted:
        out.append("rows: %r rows do not add up to duplicate + contrary + "
                   "unclassifiable + total = %d" % (answer.get("rows"), accounted))
    return out


def registration(script, corpus, expected):
    """Register one script: it must count the control corpus correctly."""
    _folder, classes, rows, _expected = read_corpus(corpus)
    answer = run_script(script, rows, classes)
    found = differences(answer, expected)
    if found:
        raise Refused("count_mis_total", "; ".join(found))
    return _row(script, corpus, rows, answer=answer)


def _row(script, corpus, rows, answer=None, expected=None):
    corpus_dir = _absolute(corpus)
    row = {
        "schema": REGISTRATION_SCHEMA,
        "corpus": {"path": str(corpus_dir),
                   "expected_sha256": sha256_file(corpus_dir / EXPECTED_NAME),
                   "rows_sha256": sha256_file(corpus_dir / ROWS_NAME),
                   "classes_sha256": sha256_file(corpus_dir / CLASSES_NAME)},
        "script": {"path": str(_absolute(script)), "sha256": sha256_file(script)},
    }
    source = answer if answer is not None else expected
    for part in ("rows",) + CHECKED:
        row[part] = source[part]
    if answer is not None:
        row["counted"] = {"rows": str(_absolute(rows)),
                          "rows_sha256": sha256_file(rows)}
    return row


def check_record(record, corpus, expected):
    """A typed count: the script first on the corpus, then on the project's rows."""
    if not isinstance(record, dict) or record.get("schema") != RECORD_SCHEMA:
        raise Refused("count_mis_total", "the record is not a %s document"
                      % RECORD_SCHEMA)
    script = record.get("script")
    path = script.get("path") if isinstance(script, dict) else None
    if not isinstance(path, str) or not path.strip():
        raise Refused("count_script_missing",
                      "the record names no count script: a typed total with no "
                      "script that measured it is a number, not a count")
    _folder, corpus_classes, corpus_rows, _expected = read_corpus(corpus)
    # 1. the script counts the control corpus as the corpus says it should
    on_corpus = run_script(path, corpus_rows, corpus_classes)
    found = differences(on_corpus, expected)
    if found:
        raise Refused("count_mis_total", "; ".join(found))
    # 2. then the same script counts the project's own rows
    rows = record.get("rows")
    classes = record.get("classes", corpus_classes)
    if not isinstance(classes, list) or not all(isinstance(one, str) and one
                                                for one in classes):
        raise Refused("count_mis_total", "the record's classes are not a list of names")
    if rows is None:
        answer, rows_path = on_corpus, corpus_rows
    else:
        if not isinstance(rows, str) or not rows.strip():
            raise Refused("count_mis_total", "the record's rows path is not a path")
        rows_path = _absolute(rows)
        answer = run_script(path, rows_path, classes)
    # 3. the record must say what that run said
    measured = {part: answer[part] for part in CHECKED}
    apart = []
    for part in CHECKED:
        if part not in TYPED_REQUIRED and part not in record:
            continue
        if record.get(part) != measured[part]:
            apart.append("%s: the record says %r, the script counted %r"
                         % (part, record.get(part), measured[part]))
    if apart:
        raise Refused("count_mis_total", "; ".join(apart))
    return _row(path, corpus, rows_path, answer=answer)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Register a count script, or check a typed count (PUB-1a).")
    parser.add_argument("--corpus", required=True, help="the control corpus folder")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--script", help="the count script to register")
    mode.add_argument("--record", help="a typed count that names its script")
    parser.add_argument("--register", default=None,
                        help="where the registration row is written")
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    report = {"ok": False, "registered": False, "code": None, "detail": "",
              "registered_row": None}
    try:
        _folder, _classes, _rows, expected = read_corpus(args.corpus)
        if args.record is not None:
            record = gate_base.read_json_file(args.record, kind="json-object",
                                              name="record")
            row = check_record(record, args.corpus, expected)
        else:
            row = registration(args.script, args.corpus, expected)
        if args.register:
            path = _absolute(args.register)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(row, indent=2, sort_keys=True) + "\n",
                                encoding="utf-8", newline="\n")
            except OSError as exc:
                raise Refused("count_script_missing",
                              "the registration row cannot be written to %s: %s: %s"
                              % (args.register, type(exc).__name__, exc)) from None
            report["registered_row"] = str(path)
    except (Refused, gate_base.InputRefused) as exc:
        report.update(code=exc.code,
                      detail=exc.detail if isinstance(exc, Refused) else str(exc))
        if isinstance(exc, gate_base.InputRefused):
            report["counts"] = exc.counts
        print(json.dumps(report, indent=2))
        return 1
    report.update(ok=True, registered=True)
    for part in ("rows",) + CHECKED:
        report[part] = row[part]
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
