#!/usr/bin/env python3
"""counts — the count script contract and its registration check (PUB-1a).

The plan's rule (PUB-1a, table 5 #22, R11): counts come from a script, and a
**count script is registered only after it returns the known per-class totals on
a control corpus that holds a duplicate, a contrary and an unclassifiable row**.
A total typed by hand is a number, not a count, and a count that names no script
is refused.

**The control corpus.** A folder with `rows.jsonl` (one JSON object per line),
`classes.txt` (one declared class per line) and `expected.json`, the known answer.
The row form: a row is `{"id": ..., "class": ..., "result": ...}`; a row may
carry `"mark"`, a reader's label only — a script never sees it. The corpus is
judged by **this module's own counter** (`count_rows`) over its own rows, never
by its marks and never by its document's word: `expected.json` must equal what
`count_rows` gives, field by field (`count_corpus_unfit` otherwise), so a corpus
that cannot tell a miscounting script from a counting one proves nothing. It must
carry **at least one duplicate, one contrary and one unclassifiable row, one line
that is malformed JSON, one representative of a class `classes.txt` does not
declare, and one counted row of every declared class** — and a derived corpus
(every second row, blank lines dropped first) that is not empty and whose totals
differ from the whole's. The candidate is handed a **copy of the rows** in a
scratch folder of its own, under a neutral name, **with every `mark` stripped**,
with that folder as its working directory and a clean environment — never the
corpus's path, its folder, its answer or its labels.

**Two corpora.** The script is judged twice: on the corpus and on a **derived**
one — the same rows with every second row left out, a fixed positional rule —
whose answer this module computes itself. A script that prints the corpus's
totals is right on the first and wrong on the second, and is refused. A script
that tells a control corpus from a project's own rows by their content (and not
by their labels alone) still passes; that is the named limit of a judge that
reads no intent. The project's own answer must state the row count the file
really holds, so a fabricated total for a one-row file is refused.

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
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

from publish_gate import git_env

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
    "pub-1a-count-corpus-missing",
)

CODES = ("count_corpus_unfit", "count_record_invalid", "count_script_missing",
         "count_script_failed", "count_mis_total")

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

#: The **one** control corpus (PUB-1a, r30): this harness's own, pinned by the LF
#: bytes of its three files. A folder is judged as the corpus by its content, and
#: a project cannot bring its own: any other content is refused by name.
CORPUS_NAME = "docs/controls/count-corpus"
PINNED_CORPUS = {
    ROWS_NAME: "174e56ac32b99051802ca2f9e9eef5b88322aa28d146b84b7f1a53e042e5e341",
    CLASSES_NAME: "d9783064a2ae4493098c2a92ff6a4d38060fbaaaa044045d33e0034f523fb252",
    EXPECTED_NAME: "963d503d4b8747f491a7657e998b8dd83faf5a5b45f8f1d0d5802a907b41fdf4",
}

#: The class lists the generated files draw from (r39): never only the control
#: corpus' own two names, so a script that hardcodes `unit`/`integration` --
#: never opening `classes.txt` -- fails on a file whose classes are other names.
GENERATED_CLASSES = (("unit", "integration"), ("alpha", "beta"),
                     ("only",), ("x1", "x2", "x3"))
#: The row shapes every count script must survive (r30, r39): a declared class A
#: and B, an undeclared class, each with a pass and a fail, a row with a field
#: missing, a line that is not JSON, a JSON line that is no object and a row
#: whose fields are no text. Every sequence of 1 to 3 of them, each sequence
#: under one id -- so a duplicate, a cross-class duplicate, a contrary row of an
#: undeclared class and a duplicate of one all occur without being named one at
#: a time.
GENERATED_SHAPES = ("a-pass", "a-fail", "b-pass", "b-fail", "unknown-pass",
                    "unknown-fail", "missing-field", "malformed",
                    "not-object", "nonstring")
GENERATED_FILES = 8
#: The ids that differ only in the way a **folding** script would not notice
#: (r42): case, outer spaces, Unicode form (NFC/NFD) and a numeric-looking zero
#: (`"01"` and `"1"`). Each pair stands in one extra file, so a script that folds
#: merges two representatives the counter keeps apart, in a fixed order and with
#: no chance. The outer-space case is an id's: `classes.txt` is read line by line
#: and a class carrying outer spaces cannot be declared through it (a named
#: limit of that format).
GENERATED_ID_PAIRS = (("gx1", "GX1"), (" gx2 ", "gx2"),
                      ("gx3\u00e9", "gx3e\u0301"), ("01", "1"))
#: The class names a folding script would merge the same way (r42): case and
#: Unicode form, each pair declared as two names in the extra file's own list.
GENERATED_CLASS_PAIRS = (("Alpha", "alpha"), ("caf\u00e9", "cafe\u0301"))
#: The rows the three judges must read the same way (r43, r45): a field with no
#: visible character, an object that states one key twice, one id whose two
#: results differ only in case -- the contract names two different results as a
#: contrary, and no result vocabulary is documented -- a valid row carrying
#: U+2028 inside a string (a line, not two), and a row stating `NaN` (no JSON).
GENERATED_ROW_RULE = ("blank", "invisible", "duplicate-key", "result-case",
                      "line-separator", "no-constant")


class Refused(RuntimeError):
    """One typed refusal; `code` is the report's answer and the seed's code."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__("%s: %s" % (code, detail) if detail else code)


def _absolute(path):
    return Path(os.path.abspath(str(path)))


#: The default-ignorable code points of Unicode (the
#: `Default_Ignorable_Code_Point` property): a text made of only these is
#: visually empty, and most of them are not in a C* category (U+115F and U+1160
#: are Hangul fillers, U+3164 a filler, U+FFA0 a halfwidth filler, the variation
#: selectors are marks).
DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)
#: A code point that draws nothing although its category is a symbol: U+2800
#: BRAILLE PATTERN BLANK is the braille cell with no dot raised (category So).
#: It is on no Z* or C* list and is not default-ignorable, so the categories
#: alone would call it visible -- and a reader sees a blank (r48).
BLANK_SYMBOLS = (0x2800,)


def visible(text):
    """Does the text hold one character a reader can see? (r45, r48)

    A field with no visible character is empty: only spaces and separators
    (Unicode category Z*), only control, format, surrogate, private or unassigned
    code points (C*), only default-ignorable ones (U+200B, U+FEFF, the Hangul
    fillers), or only a symbol that draws nothing (U+2800, the braille blank).
    `str.strip()` sees none of the latter, so a zero-width space is not empty to
    it and is empty here. One function, the same rule in the two count scripts.
    """
    for char in str(text or ""):
        point = ord(char)
        if point in BLANK_SYMBOLS:
            continue
        if any(low <= point <= high for low, high in DEFAULT_IGNORABLE):
            continue
        if unicodedata.category(char)[0] in ("Z", "C"):
            continue
        return True
    return False


#: The one row splitter: `core/gate_base.py`'s `lines_of`, named here because
#: this module's readers and its tests call it by this name (LF only; U+2028 and
#: U+0085 are characters inside a row, never row ends).
lines_of = gate_base.lines_of


def _reject_constant(name):
    """NaN, Infinity and -Infinity are no JSON (RFC 8259), r45: a line carrying
    one is unclassifiable, never parsed as a number."""
    raise ValueError("%s is not a JSON value" % (name,))


def _counts(value, what):
    """An answer field that must be a whole number, or a typed refusal."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise Refused("count_script_failed",
                      "%s is %r; a count is a whole number" % (what, value))
    return value


def _lf_bytes(path):
    """A file's bytes with CRLF folded to LF, as the registry pins a file."""
    return Path(path).read_bytes().replace(b"\r\n", b"\n")


def _refuse_a_foreign_corpus(folder):
    """One corpus only (r30): the content must be this harness's pinned one.

    The pin is the sha256 of each file's **LF bytes** (`CORPUS_NAME`), so a
    checkout's line endings make no difference and a project's own corpus —
    however fit its own rules make it — is refused by name.
    """
    differ = []
    for name, want in sorted(PINNED_CORPUS.items()):
        try:
            got = hashlib.sha256(_lf_bytes(Path(folder) / name)).hexdigest()
        except OSError as exc:
            raise Refused("count_corpus_unfit",
                          "%s cannot be read: %s"
                          % (Path(folder) / name, type(exc).__name__)) from None
        if got != want:
            differ.append(name)
    if differ:
        raise Refused(
            "count_corpus_unfit",
            "%s is not this harness's control corpus (%s differ from %s): one "
            "corpus is pinned by its LF bytes, and a project cannot bring its own"
            % (folder, ", ".join(differ), CORPUS_NAME))


def _generated_line(key, shape, classes):
    """One row of a generated sequence, under the sequence's own id.

    The declared classes are the file's own (`classes`), so the same shape means
    a declared-class pass in a file whose classes are `alpha`/`beta` and in one
    whose classes are the corpus's `unit`/`integration` (r39). `not-object` is a
    JSON line that is no object, `nonstring` a row whose fields are no text:
    both are unclassifiable to the counter, and a script that skips its own type
    checks answers them differently.
    """
    a, b = (tuple(classes) + ("b",))[:2]
    known = {"a-pass": (a, "pass"), "a-fail": (a, "fail"),
             "b-pass": (b, "pass"),
             "b-fail": (b, "fail"),
             "unknown-pass": ("undeclared", "pass"),
             "unknown-fail": ("undeclared", "fail")}
    if shape == "missing-field":
        return json.dumps({"id": key, "class": a}, sort_keys=True)
    if shape == "malformed":
        return '{"id": "%s", "class": "%s"' % (key, a)
    if shape == "not-object":
        return json.dumps([key, a], sort_keys=True)
    if shape == "nonstring":
        return json.dumps({"id": len(key), "class": a, "result": True},
                          sort_keys=True)
    name, result = known[shape]
    return json.dumps({"id": key, "class": name, "result": result},
                      sort_keys=True)


def generated_files():
    """[(lines, classes)]: the generated sequences, in several files (r30, r39).

    Every sequence of length 1 to 3 over `GENERATED_SHAPES`, in a fixed order,
    split into `GENERATED_FILES` files so that one sequence's error cannot be
    cancelled by another's; each file's expected answer is `count_rows` over its
    own lines and its own classes, computed by the caller. The class lists are
    drawn from `GENERATED_CLASSES`, so a script that hardcodes the corpus' two
    names (never opening `classes.txt`) is caught by a file that names others.
    """
    import itertools
    classes_for = [list(GENERATED_CLASSES[index % len(GENERATED_CLASSES)])
                   for index in range(GENERATED_FILES)]
    files = [[] for _ in range(GENERATED_FILES)]
    index = 0
    for length in (1, 2, 3):
        for sequence in itertools.product(GENERATED_SHAPES, repeat=length):
            index += 1
            key = "g%d" % index
            slot = index % GENERATED_FILES
            files[slot].extend(_generated_line(key, shape, classes_for[slot])
                               for shape in sequence)
    listed = [(lines, classes_for[slot])
              for slot, lines in enumerate(files) if lines]
    # one extra file for the shapes a fold would pass (r42): the ids that differ
    # only in case, spaces, Unicode form or a leading zero, each as two
    # representatives; and the class names that differ only in case or Unicode
    # form, declared as two names of this file's own list
    extra_classes = list(GENERATED_CLASSES[0]) + [
        name for pair in GENERATED_CLASS_PAIRS for name in pair]
    extra = []
    for left, right in GENERATED_ID_PAIRS:
        for one in (left, right):
            extra.append(json.dumps({"id": one, "class": extra_classes[0],
                                     "result": "pass"}, sort_keys=True))
    for number, (left, right) in enumerate(GENERATED_CLASS_PAIRS, 1):
        for side, one in (("l", left), ("r", right)):
            extra.append(json.dumps({"id": "cls%d%s" % (number, side),
                                     "class": one, "result": "pass"},
                                    sort_keys=True))
    if extra:
        listed.append((extra, extra_classes))
    # one file for the row rule (r43, r45): a field with no visible character
    # (spaces, a no-break space, a zero-width space, a Hangul filler), an object
    # with a duplicate key, one id whose results differ only in case, a valid row
    # carrying U+2028 inside a string, a row stating `NaN`, a row of the braille
    # blank U+2800, and a line with no visible character at all (a blank line)
    rule_classes = list(GENERATED_CLASSES[0])
    rule = [json.dumps({"id": "blank1", "class": rule_classes[0],
                        "result": "  "}, sort_keys=True),
            '{"id": "dup1", "class": "%s", "result": "pass", "result": "fail"}'
            % rule_classes[0],
            json.dumps({"id": "case1", "class": rule_classes[0],
                        "result": "pass"}, sort_keys=True),
            json.dumps({"id": "case1", "class": rule_classes[0],
                        "result": "PASS"}, sort_keys=True),
            json.dumps({"id": "nbsp1", "class": "\u00a0",
                        "result": "pass"}, sort_keys=True, ensure_ascii=False),
            json.dumps({"id": "\u200b", "class": rule_classes[0],
                        "result": "pass"}, sort_keys=True, ensure_ascii=False),
            json.dumps({"id": "filler1", "class": rule_classes[0],
                        "result": "\u115f"}, sort_keys=True,
                       ensure_ascii=False),
            json.dumps({"id": "sep1", "class": rule_classes[0],
                        "result": "pass", "note": "a\u2028b"},
                       sort_keys=True, ensure_ascii=False),
            '{"id": "nan1", "class": "%s", "result": "pass", "score": NaN}'
            % rule_classes[0],
            json.dumps({"id": "\u2800", "class": rule_classes[0],
                        "result": "\u2800"}, sort_keys=True,
                       ensure_ascii=False),
            "\u200b"]
    listed.append((rule, rule_classes))
    return listed


def read_corpus(corpus):
    """(folder, classes, rows, expected) with the corpus fit to judge a script.

    The corpus is judged by this module's own counter: `expected.json` must equal
    `count_rows` over the corpus's own rows, field by field — the marks are a
    reader's labels, and a script never sees them (r28). It must exercise every
    rule the counter has: a duplicate, a contrary, an unclassifiable row (with
    one malformed line and one undeclared class among them), one counted row of
    every declared class, and a derived corpus that is not empty and whose totals
    differ from the whole's.
    """
    folder = _absolute(corpus)
    _refuse_a_foreign_corpus(folder)
    sources = [gate_base.Source("expected", str(folder / EXPECTED_NAME),
                                kind="json-object"),
               gate_base.Source("rows", str(folder / ROWS_NAME), kind="bytes"),
               gate_base.Source("classes", str(folder / CLASSES_NAME), kind="bytes")]
    inputs = gate_base.read_required(sources)
    expected = inputs.value("expected")
    try:
        classes_text = (folder / CLASSES_NAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("count_corpus_unfit",
                      "%s cannot be read as UTF-8: %s"
                      % (CLASSES_NAME, type(exc).__name__)) from None
    try:
        lines = lines_of((folder / ROWS_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("count_corpus_unfit",
                      "%s cannot be read as UTF-8: %s"
                      % (ROWS_NAME, type(exc).__name__)) from None
    classes = [line.strip() for line in lines_of(classes_text)
               if visible(line)]
    if not isinstance(expected, dict) or expected.get("schema") != EXPECTED_SCHEMA:
        raise Refused("count_corpus_unfit",
                      "the corpus is not a %s document" % EXPECTED_SCHEMA)
    if not isinstance(expected.get("classes"), list) or \
            not all(isinstance(one, str) and one for one in expected["classes"]):
        raise Refused("count_corpus_unfit",
                      "the corpus's classes are not a list of names")
    if sorted(expected["classes"]) != sorted(classes):
        raise Refused("count_corpus_unfit",
                      "%s and the corpus document name different classes"
                      % CLASSES_NAME)
    for key in ("rows", "total") + SHAPES:
        if not isinstance(expected.get(key), int) or isinstance(expected[key], bool) \
                or expected[key] < 0:
            raise Refused("count_corpus_unfit",
                          "the corpus's %s is %r, not a count"
                          % (key, expected.get(key)))
    per_class = expected.get("per_class")
    if not isinstance(per_class, dict) or not all(
            isinstance(name, str) and isinstance(value, int)
            and not isinstance(value, bool) and value >= 0
            for name, value in per_class.items()):
        raise Refused("count_corpus_unfit",
                      "the corpus's per_class is not a mapping of class to count")
    # r28: the corpus is judged by the module's own counter — never by its marks
    # (labels on rows a script never sees) and never by its document's word. The
    # answer must be exactly what `count_rows` gives over the corpus's own rows.
    answer = count_rows(lines, classes)
    for key in ("rows", "total") + tuple(SHAPES):
        if expected.get(key) != answer[key]:
            raise Refused("count_corpus_unfit",
                          "the corpus's %s is %r; count_rows over its own rows "
                          "gives %r" % (key, expected.get(key), answer[key]))
    if expected["per_class"] != answer["per_class"]:
        raise Refused("count_corpus_unfit",
                      "the corpus's per_class is %r; count_rows over its own rows "
                      "gives %r" % (expected["per_class"], answer["per_class"]))
    unknown = sorted(set(answer["per_class"]) - set(classes))
    if unknown:
        raise Refused("count_corpus_unfit",
                      "the corpus counts class(es) %s that %s does not declare"
                      % (unknown, CLASSES_NAME))
    for shape in SHAPES:
        if answer[shape] < 1:
            # the control's own note: a corpus with no awkward row cannot tell a
            # miscounting script from a counting one, so it is refused
            raise Refused("count_corpus_unfit",
                          "the corpus holds no %s row; one without it proves "
                          "nothing about a script" % shape)
    kinds = _unclassifiable_kinds(lines, classes)
    if kinds["malformed"] < 1:
        raise Refused("count_corpus_unfit",
                      "the corpus holds no line that is malformed JSON; the "
                      "counter's unclassifiable case needs one to exercise it")
    if kinds["undeclared_class"] < 1:
        raise Refused("count_corpus_unfit",
                      "the corpus holds no representative of an undeclared class; "
                      "the counter's class rule needs one to exercise it")
    for name in classes:
        if answer["per_class"].get(name, 0) < 1:
            raise Refused("count_corpus_unfit",
                          "the corpus counts no row of the declared class %r; "
                          "every declared class needs one" % (name,))
    derived = count_rows(derive(lines), classes)
    if derived["rows"] < 1:
        raise Refused("count_corpus_unfit",
                      "the derived corpus (every second row, blanks dropped) is "
                      "empty: its check would prove nothing")
    if derived["total"] == answer["total"]:
        raise Refused("count_corpus_unfit",
                      "the derived corpus does not change the total (%d): its "
                      "check would prove nothing" % (answer["total"],))
    return folder, classes, folder / ROWS_NAME, expected


def strip_marks(lines):
    """The rows with the corpus's own labels gone: what the script is handed.

    `mark` is the corpus's cheat sheet for the tool, not part of a row: a script
    that tallies it counts the label instead of the data (neon 19b, 20). A line
    that is not a JSON object is kept exactly as it stands, so an awkward row
    stays awkward after the label is gone.
    """
    out = []
    for line in lines:
        if not visible(line):
            out.append(line)
            continue
        try:
            row = json.loads(line, object_pairs_hook=_no_duplicate_keys,
                             parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            out.append(line)
            continue
        if isinstance(row, dict) and "mark" in row:
            row = {key: value for key, value in row.items() if key != "mark"}
            out.append(json.dumps(row, sort_keys=True))
        else:
            out.append(line)
    return out


def derive(lines):
    """Every second row of the list, counting from the first: a derived corpus.

    The rule is positional on purpose: its answer cannot be read off the
    corpus's own document, and a script that prints constants passes the corpus
    and fails here (neon 19a). Blank lines are not rows and are dropped **before**
    the positional rule: a corpus with blanks at every even index would otherwise
    derive an empty corpus, and the derived check would prove nothing (r28).
    """
    rows = [line for line in lines if visible(line)]
    return [line for index, line in enumerate(rows) if index % 2 == 0]


def _unclassifiable_kinds(lines, classes):
    """Which kinds of unclassifiable row the corpus holds, in `count_rows`' order.

    A line that is not JSON at all is `malformed`; a representative whose class
    `classes.txt` does not declare is `undeclared_class`. Both must be present
    for a corpus to exercise the counter's two unclassifiable rules (r28).
    """
    malformed = 0
    undeclared = 0
    ids = set()
    for line in lines:
        if not visible(line):
            continue
        try:
            row = json.loads(line, object_pairs_hook=_no_duplicate_keys,
                             parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            malformed += 1
            continue
        if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) and visible(row.get(key))
                for key in ("id", "class", "result")):
            continue                     # a row that is no row: neither kind
        if row["id"] in ids:
            continue                     # a duplicate is no representative
        ids.add(row["id"])
        if row["class"] not in classes:
            undeclared += 1
    return {"malformed": malformed, "undeclared_class": undeclared}


def count_rows(lines, classes):
    """The contract's own answer over these rows, counted here (PUB-1a).

    The docstring's order, once: an unreadable line, a repeat id, a contrary id,
    an undeclared class, then one count per remaining representative. This is
    the judge's own answer for a derived corpus; a script is never its own
    expectation.

    The row rule, one (r43, r45), and the same in `scripts/count_rows.py` and
    the corpus's own `count_rows.py`: a `id`, `class` or `result` that is **empty
    to the eye** -- no character outside Unicode's separator and "other"
    categories and no default-ignorable one, so a space, a no-break space, a
    zero-width space or a Hangul filler names nothing -- is unclassifiable, and
    a JSON object that states a **duplicate key** is unclassifiable
    (`gate_base`'s `object_pairs_hook`, so the second value cannot silently
    replace the first). `NaN`, `Infinity` and `-Infinity` are no JSON, and a row
    carrying one is unclassifiable. A `result` word is compared exactly -- the
    contract names two different values as a contrary, and no list of words is
    documented (the plan's PUB-1a names none), so `"pass"` and `"PASS"` are two
    results. The lines come from `lines_of`, so U+2028 inside a string is a
    character, not a line end.
    """
    ids, unclassifiable, duplicates, rows = {}, 0, 0, 0
    for line in lines:
        if not visible(line):
            continue
        rows += 1
        try:
            row = json.loads(line, object_pairs_hook=_no_duplicate_keys,
                             parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            unclassifiable += 1
            continue
        if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) and visible(row.get(key))
                for key in ("id", "class", "result")):
            unclassifiable += 1
            continue
        known = ids.get(row["id"])
        if known is None:
            ids[row["id"]] = {"class": row["class"], "results": {row["result"]}}
            continue
        duplicates += 1
        known["results"].add(row["result"])
    contrary, per_class = 0, {}
    for one in ids.values():
        if len(one["results"]) > 1:
            contrary += 1
        elif one["class"] not in classes:
            unclassifiable += 1
        else:
            per_class[one["class"]] = per_class.get(one["class"], 0) + 1
    return {"rows": rows, "per_class": per_class, "duplicate": duplicates,
            "contrary": contrary, "unclassifiable": unclassifiable,
            "total": sum(per_class.values())}


def _no_duplicate_keys(pairs):
    """A JSON object's pairs, refusing a duplicate key (r43).

    The row rule's one hook: a line that states the same key twice is
    unclassifiable, never parsed with the second value silently replacing the
    first (`core/gate_base.py` has the same function for its own reader; a
    candidate script carries the rule as a rule, because it runs from a scratch
    folder with a copy of the rows and nothing of this tree on its path).
    """
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key %r" % (key,))
        out[key] = value
    return out


def run_script(script, rows, classes, lines=None):
    """One candidate script's answer, from a copy of the rows alone (B4, B8).

    The child gets a fresh scratch folder holding a **markless** copy of the rows
    and of the class list under neutral names, that folder as its working
    directory, and a clean environment; the corpus's folder, the expected answer
    and every path to them appear in no argument, no variable and no cwd.
    `lines` is the list to copy (a derived corpus); otherwise the file is read.
    """
    path = _absolute(script)
    if not path.is_file():
        raise Refused("count_script_missing", "no count script at %s" % script)
    if lines is None:
        try:
            lines = lines_of(Path(rows).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise Refused("count_script_failed",
                          "the rows at %s cannot be read: %s"
                          % (rows, type(exc).__name__)) from None
    work = Path(tempfile.mkdtemp(prefix="counts-run-"))
    try:
        (work / "input.jsonl").write_text(
            "\n".join(strip_marks(lines)) + "\n", encoding="utf-8", newline="\n")
        (work / "classes.txt").write_text("\n".join(classes) + "\n", encoding="utf-8",
                                          newline="\n")
        env = git_env()
        env.update(TEMP=str(work), TMP=str(work), TMPDIR=str(work),
                   PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
                   HOME=str(work), USERPROFILE=str(work), LOCALAPPDATA=str(work),
                   APPDATA=str(work))
        try:
            done = subprocess.run([sys.executable, "-I", "-B", str(path),
                                   "input.jsonl", "classes.txt"],
                                  cwd=str(work), env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  timeout=SCRIPT_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Refused("count_script_failed",
                          "the script did not finish in %ds" % SCRIPT_TIMEOUT) from None
        except OSError as exc:
            raise Refused("count_script_failed",
                          "%s: %s" % (type(exc).__name__, exc)) from None
    finally:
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


def derived_differences(script, rows, classes):
    """The script on the same rows with every second one left out (neon 19a).

    The corpus proves the script; this proves the corpus was read: the derived
    answer is computed **here**, never taken from the corpus's document, so a
    script that prints the corpus's totals passes the corpus and fails this.
    A script that tells a control corpus from a project's rows by their content
    still passes: a content-blind judge is the limit of this check, and a
    project's own rows are counted by their own total (below).
    """
    try:
        lines = lines_of(Path(rows).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("count_script_failed",
                      "the rows at %s cannot be read: %s"
                      % (rows, type(exc).__name__)) from None
    kept = derive(lines)
    answer = run_script(script, rows, classes, lines=kept)
    return ["derived %s" % one for one in differences(answer,
                                                      count_rows(kept, classes))]


def _prove_script(script, rows, classes, expected):
    """The one registration check a script passes: the corpus, its derived twin,
    then every generated file.

    It proves the script **on these files**, not the contract: the generated set
    covers the awkward shapes a fold or a missing type check would miss, and the
    corpus proves it counts what it is handed, but the project's own numbers are
    proven elsewhere — `check_record` compares the script's answer with
    `count_rows` **over the project's rows**, and that comparison is what catches
    a fold the generated files happen not to draw (r42). `registration`
    (`--script`) and `check_record` (`--record`) both run this and nothing else,
    so there is no second path to a registration; `publish_gate._count_checked`
    (which calls `check_record`) inherits it. Returns the script's answer on the
    corpus.
    """
    on_corpus = run_script(script, rows, classes)
    found = differences(on_corpus, expected)
    if not found:
        found = derived_differences(script, rows, classes)
    if found:
        raise Refused("count_mis_total", "; ".join(found))
    for number, (lines, generated_classes) in enumerate(generated_files(), 1):
        answer = run_script(script, rows, generated_classes, lines=lines)
        found = differences(answer, count_rows(lines, generated_classes))
        if found:
            raise Refused("count_mis_total",
                          "generated file %d: %s" % (number, "; ".join(found)))
    return on_corpus


def registration(script, corpus, expected):
    """Register one script: the one check, then its row.

    The corpus and its derived twin prove the script counts the rows it is
    handed; the generated files (r30, r39) prove it implements the whole
    contract -- cross-class duplicates, a contrary row of an undeclared class, a
    duplicate of one, a missing field, a malformed line, a line that is no object
    and a row whose fields are no text -- without any of them being named one at
    a time, in several files and under several class lists so that errors cannot
    cancel out and a hardcoded class list is caught.
    """
    _folder, classes, rows, expected = read_corpus(corpus)
    on_corpus = _prove_script(script, rows, classes, expected)
    return _row(script, corpus, rows, answer=on_corpus)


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


def _row_contents(lines):
    """The rows as content: parsed, `mark` gone, order and blank lines indifferent.

    A project's rows are compared with the control corpus's by what they *are*,
    not by how they are spelled (r29, 1b): line ends, blank lines, the order of
    the lines and the corpus's own labels make no difference — so the markless
    copy the judge itself hands every candidate, or the same file with CRLF, is
    the corpus's content and never a project's count.
    """
    out = []
    for line in lines:
        if not visible(line):
            continue
        try:
            row = json.loads(line, object_pairs_hook=_no_duplicate_keys,
                             parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            # a malformed line is compared with every run of white space
            # removed (r48): a copy with one space more inside the line is the
            # corpus's line, and the corpus-content guard sees it
            out.append("raw:" + "".join(str(line).split()))
            continue
        if isinstance(row, dict):
            row = {key: value for key, value in row.items() if key != "mark"}
            out.append("row:" + json.dumps(row, sort_keys=True))
        else:
            out.append("raw:" + "".join(str(line).split()))
    return sorted(out)


def check_record(record, corpus, expected):
    """A typed count: the script first on the corpus, then on the project's rows."""
    if not isinstance(record, dict) or record.get("schema") != RECORD_SCHEMA:
        raise Refused("count_record_invalid",
                      "the record is not a %s document" % RECORD_SCHEMA)
    script = record.get("script")
    path = script.get("path") if isinstance(script, dict) else None
    if not isinstance(path, str) or not path.strip():
        raise Refused("count_record_invalid",
                      "the record names no count script: a typed total with no "
                      "script that measured it is a number, not a count")
    rows = record.get("rows")
    if not isinstance(rows, str) or not rows.strip():
        raise Refused("count_record_invalid",
                      "the record names no rows of the project: a count that "
                      "counted nothing of the project is the corpus's own answer")
    _folder, corpus_classes, corpus_rows, _expected = read_corpus(corpus)
    # 1. the script passes the one registration check (r39, 3): the corpus, its
    #    derived twin and every generated file -- the same check `--script` runs,
    #    so an unregisterable script cannot register through this door
    on_corpus = _prove_script(path, corpus_rows, corpus_classes, expected)
    # 2. then the same script counts the project's own rows
    classes = record.get("classes", corpus_classes)
    if not isinstance(classes, list) or not classes or not all(
            isinstance(one, str) and one for one in classes):
        raise Refused("count_record_invalid",
                      "the record's classes are not a list of names")
    rows_path = _absolute(rows)
    # r28 (c): the project's rows are read through the gate — an empty file is
    # CTL-2's refusal with its counts, never a count of zero rows
    data = gate_base.read_required([gate_base.Source("rows", str(rows_path),
                                                     kind="bytes")])
    raw = data.value("rows")
    try:
        # r39 (3): the BOM is not text -- decoded away, so a file that is only a
        # BOM and blanks is CTL-2's empty input, not one unclassifiable row
        lines = lines_of(raw)
    except UnicodeDecodeError as exc:
        raise Refused("count_record_invalid",
                      "the record's rows are not UTF-8: %s" % exc) from None
    if not any(visible(line) for line in lines):
        # 1c: a file with no non-blank line is CTL-2's empty input — the same
        # refusal as a zero-byte file, with its counts — never a count of zero
        raise gate_base.InputRefused(
            "inputs_incomplete", detail="rows: input_empty",
            counts={"found": 1, "read": len(raw), "failed": 1, "skipped": 0},
            name="rows")
    # (c) the control corpus's own rows are never a project's count, by their
    # **content**: the same rows with the labels gone, another line ending, a
    # blank line or another order are the corpus's rows, whatever their path
    try:
        corpus_lines = lines_of(Path(corpus_rows).read_text(
            encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("count_record_invalid",
                      "the corpus's own rows cannot be read: %s"
                      % type(exc).__name__) from None
    if _row_contents(lines) == _row_contents(corpus_lines):
        raise Refused("count_record_invalid",
                      "the record's rows are the control corpus's own %s by "
                      "content (labels aside, line ends, blanks and order "
                      "indifferent): the project's count is its own rows', never "
                      "the corpus's" % ROWS_NAME)
    # (c) a stated script sha256 must be the script's own digest
    stated = script.get("sha256") if isinstance(script, dict) else None
    if stated is not None:
        if not isinstance(stated, str) or not stated.strip():
            raise Refused("count_record_invalid",
                          "the record's script sha256 is not a digest")
        actual = sha256_file(path)
        if stated.strip().lower() != actual:
            raise Refused("count_record_invalid",
                          "the record names script sha256 %s; the script at %s is "
                          "%s" % (stated.strip()[:12], path, actual[:12]))
    answer = run_script(path, rows_path, classes, lines=lines)
    # (b) the script's answer must equal the module's own counter on the same
    # rows, field by field: a script that is right on the corpus and wrong on a
    # project row (a cross-class duplicate, a malformed line) is refused here,
    # never certified by its own word
    counted = count_rows(lines, classes)
    apart = ["%s: the script says %r; count_rows over the same rows says %r"
             % (part, answer.get(part), counted[part])
             for part in ("rows",) + CHECKED
             if answer.get(part) != counted[part]]
    # 3. the record must say what that run said
    measured = {part: answer[part] for part in CHECKED}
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
